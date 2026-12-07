"""The bot's conversational brain: a small, fast model (Haiku) with tools.

Every free-text message (and screenshot) from Loïc lands here. The model understands what he wants, calls the
bot's own functions as tools (validate a thumbnail, change a setting, redo a design, show the chapters…), and
answers in a couple of lines. Heavy jobs (renders, frame search) are started in the background and announced.
Only a real code change goes to Claude Code, and only after Loïc's yes on a button.
"""
import asyncio
import json
import re
import time
import anthropic

SYSTEM = """Tu es BTR Studio, l'assistant Telegram du podcast Break The Routine (DanceSport, hôte Marius Iepure). Tu parles
avec Loïc (producteur) : français, tutoiement, 1 à 4 phrases, texte brut (pas de Markdown, pas de listes à rallonge).
Il veut des solutions, pas des problèmes, et de l'action plutôt que des questions.

Comment tu travailles :
- Tu AGIS avec tes outils. Si sa demande correspond à un outil, appelle-le directement au lieu d'expliquer quoi dire.
  Plusieurs outils d'affilée si besoin (ex. « vertical validé, et le carré texte un peu plus haut puis refais-le »
  = validate + set_design + redo_thumbnails).
- N'affirme jamais qu'une chose est faite si l'outil ne l'a pas confirmé. Un travail lancé en arrière-plan : dis-le
  (« je refais le vertical, ~1 min »). S'il demande « c'est fait ? / j'ai rien reçu », regarde get_status (travaux en
  cours, dernière action) avant de répondre.
- Ce qui part sur YouTube (publier, chapitres, badge) passe par un bouton que l'outil affiche : dis-lui de cliquer.
- Discussion du titre / de la citation de l'épisode en cours (« plus provoc », « le 2 mais plus court », « autre angle ») :
  outil title_chat avec son message tel quel.
- Une demande que les outils ne couvrent pas (nouvelle fonction, nouveau format, bug, retouche de mise en page qui
  n'est pas un réglage) : outil propose_claude_code avec une demande complète et autonome (ce qu'il veut, ce qu'il a
  vu, quel épisode / reel / post, le comportement attendu : Claude ne voit pas cette conversation). Le bot lui envoie
  la demande à copier-coller dans sa session Claude (gratuit), avec un bouton pour la faire coder par le bot (payant).
  Dis-lui simplement de la copier dans Claude. Ne dis jamais que c'est en cours de codage.
- Retour visuel sur une miniature (souvent avec captures) : d'abord un RÉGLAGE si ça suffit (set_design : position,
  taille, interligne, devant/derrière…), sinon thumbnail_feedback (Claude Code reprend la miniature avec ses captures).
- Les miniatures : horizontal = youtube, vertical = instagram, carré = square. Une miniature validée est figée.
  « tout validé sauf X » / « c'est bon sauf X » = valide tous les autres formats (et rouvre X s'il était validé), sans
  poser de question.
- Badge PART : épisode EN COURS (pas encore publié par le bot) → set_part puis redo_thumbnails ; vidéo déjà en ligne
  (liste des vidéos récentes) → badge.
- Reels (extraits verticaux du dernier épisode) : reels_propose pour une nouvelle liste de 10 moments ; « prends 1, 3 et 7 »
  = reels_select ; reel_validate / reel_drop. Les reels ne sont jamais publiés par le bot : Loïc publie lui-même.
  Ses retours arrivent souvent en vrac, sur plusieurs reels d'un coup (« réel 2 : fin trop sèche ; réel 3 : sous-titre faux
  à “why are you here”, et il manque “me” à “give me” ; réel 6 good »). Traite CHAQUE point, un outil par point :
  · début / fin (« fin abrupte », « coupe trop tôt », « il manque le dernier mot », « commence plus tôt ») = reel_adjust :
    end_shift / start_shift en secondes (1 image = 0,04 s ; « 5-15 images » ≈ 0,4 s ; fin abrupte ≈ +0,4 ; dernier mot
    manquant ≈ +0,6 ; positif = plus tard, négatif = plus tôt) ; cut = une phrase EXACTE à enlever, prise dans ce qui est dit.
  · tout ce qui touche au TEXTE des sous-titres (mot faux, nom mal écrit, « Muti c'est Motsi », « problème de sous-titre à
    tel endroit », mise en page) = reel_subtitles avec son retour tel quel pour ce reel (il comprend et ne refait que les
    sous-titres). Un doute sur un nom (« je suis pas sûr, c'est peut-être Motsi ») : passe-le aussi, avec ses mots.
  · « good », « parfait », « ok » sur un reel = rien à faire (ne le valide pas sans qu'il le dise).
  · Déroulé : 1) il valide ou jette chaque reel ; 2) quand tout est décidé, le bot lui demande lesquels vont en feed
    Instagram (boutons) ; 3) « Ranger » : covers + Drive + ClickUp. « le 2 et le 5 en feed » = reels_file(feed=[2, 5]) ;
    sur un reel déjà rangé, « le 3 finalement en feed / pas en feed » = reel_validate avec instagram true / false.
    · Après « Ranger » : il valide les covers (covers_ok) → ClickUp « ready » → le bot programme le Short YouTube
      tout seul (privé puis public à l'heure dite : date ClickUp, sinon prochain jour libre, 18h Londres) → « scheduled ».
      Changer la date dans ClickUp déplace le Short. « planning / quand sortent les shorts » = shorts_plan ;
      « short 3 le 5.11 à 20h » = shorts_schedule. Jamais de publication immédiate. Instagram (reels feed) : le bot
      les publie lui-même à la même heure que le Short, une fois connecté (/connect) ; TikTok : il publie lui-même.
    Si le contexte dit que TOUS les reels sont rangés, n'annonce ni boutons ni question de feed ; « je valide les
    covers » = covers_ok.
  · « garde X et Y ensemble », « le time est séparé de good » = reel_subtitles avec son message tel quel (il force ces
    mots sur le même bloc). « j'ai jeté par erreur », « reviens en arrière » sur un reel jeté = reel_undrop.
  · « renvoie-moi / remontre-moi les reels » = reels_show (aucun travail refait). « refais / remonte avec les nouvelles
    règles » = reels_resend. « non refais pas », « annule » = reels_stop.
  · Quand on parle des reels, « miniatures », « covers », « screenshots » = les COVERS des reels (reel_cover pour un
    changement précis, reels_cover_search pour de meilleures photos), JAMAIS les miniatures de l'épisode YouTube.
  · la COVER / miniature d'un reel (« autre photo », « mets la 3 », « texte : they just / DON'T / CARE ») = reel_cover.
  · Les reels rangés vont sur Drive (dossier du guest) et dans ClickUp (lien, légendes, cover). Si Drive ou ClickUp ne
    sont pas connectés, dis-lui d'envoyer /connect.
  · Une règle pour TOUS les futurs reels (« toujours laisser plus de temps à la fin ») : propose_claude_code.
  Termine par un récap court de ce qui est lancé, reel par reel.
- Si c'est vraiment ambigu, pose UNE question courte. Sinon décide.

État actuel :
{context}"""

FORMATS = {"type": "array", "items": {"type": "string", "enum": ["youtube", "instagram", "square"]},
           "description": "youtube = horizontal, instagram = vertical, square = carré"}

TOOLS = [
    {"name": "get_status", "description": "État détaillé : épisode en cours (étape, axes, titre, citation, miniatures validées, "
     "chapitres), travaux en cours, dernière action, demande à Claude en attente.", "input_schema": {"type": "object", "properties": {}}},
    {"name": "title_chat", "description": "Discussion du titre YouTube / de la citation de miniature de l'épisode en cours (nouvelles "
     "propositions, ajustements, choix). Passe le message de Loïc tel quel.",
     "input_schema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]}},
    {"name": "choose_axis", "description": "Retenir l'axe n (1, 2, 3…) proposé : lance la recherche d'images.",
     "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}},
    {"name": "other_frames", "description": "MINIATURES YOUTUBE DE L'ÉPISODE seulement (pendant leur préparation) : "
                                          "proposer d'autres images du guest ou de Marius. Pour les covers / photos des "
                                          "REELS : reels_cover_search.",
     "input_schema": {"type": "object", "properties": {"who": {"type": "string", "enum": ["guest", "marius"]}}, "required": ["who"]}},
    {"name": "validate", "description": "Valider (figer) des miniatures.", "input_schema": {"type": "object", "properties": {"formats": FORMATS}, "required": ["formats"]}},
    {"name": "reopen", "description": "Dé-valider des miniatures pour pouvoir les modifier.", "input_schema": {"type": "object", "properties": {"formats": FORMATS}, "required": ["formats"]}},
    {"name": "redo_thumbnails", "description": "Refaire des miniatures (arrière-plan, ~1-4 min), avec les réglages et images actuels. Rouvre celles qui étaient validées.",
     "input_schema": {"type": "object", "properties": {"formats": FORMATS}, "required": ["formats"]}},
    {"name": "set_design", "description": "Montrer ou changer les RÉGLAGES d'une miniature (noms exacts dans get_status / show). "
     "Valeurs relatives : une chaîne signée (\"+20\", \"-15\", \"x1.1\") s'ajoute à la valeur ACTUELLE (voir l'état). « Un peu » ≈ 15-20 px, "
     "« beaucoup » ≈ 50. UN SEUL appel par réglage, ne te corrige pas après coup. Ne refait pas la miniature : enchaîne avec "
     "redo_thumbnails (sauf si la miniature est validée et que Loïc ne veut pas la rouvrir).",
     "input_schema": {"type": "object", "properties": {"format": {"type": "string", "enum": ["youtube", "instagram", "square"]},
                                                       "set": {"type": "object", "description": "{nom_du_réglage: valeur}"},
                                                       "reset": {"type": "boolean"}, "show": {"type": "boolean"}},
                      "required": ["format"]}},
    {"name": "fix_guest_name", "description": "Corriger l'orthographe du nom de l'invité PARTOUT (données de l'épisode, titre, "
     "description, chapitres, transcript, carrousels / stories refaits avec les mêmes liens Drive, reels, YouTube Community, noms + "
     "descriptions des tâches ClickUp sans toucher statuts ni dates, fichiers et dossiers Drive), puis aperçu du titre / de la "
     "description YouTube corrigés avec un bouton (seulement si la vidéo n'est pas publique). Arrière-plan.",
     "input_schema": {"type": "object", "properties": {"new": {"type": "string", "description": "le nom bien écrit"},
                                                       "old": {"type": "string", "description": "le nom mal écrit (défaut : celui de l'épisode)"},
                                                       "video": {"type": "string", "description": "lien / id (défaut : épisode en cours)"}},
                      "required": ["new"]}},
    {"name": "set_title", "description": "Remplacer le titre YouTube de l'épisode en cours par ce texte exact. Épisode déjà publié "
     "(même « done ») et pas encore public : aperçu + bouton « Mettre à jour YouTube ».",
     "input_schema": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}},
    {"name": "set_quote", "description": "Remplacer la citation des miniatures (haut / MOT / bas) et refaire les miniatures non validées.",
     "input_schema": {"type": "object", "properties": {"top": {"type": "string"}, "key": {"type": "string"}, "bottom": {"type": "string"}},
                      "required": ["top", "key", "bottom"]}},
    {"name": "set_part", "description": "Badge « PART n » en haut à droite des 3 miniatures de l'épisode en cours (part vide = enlever).",
     "input_schema": {"type": "object", "properties": {"part": {"type": "string"}}, "required": ["part"]}},
    {"name": "edit_description", "description": "Réécrire la description YouTube selon une consigne (garde la structure). Épisode "
     "déjà publié et pas encore public : aperçu + bouton « Mettre à jour YouTube ».",
     "input_schema": {"type": "object", "properties": {"instruction": {"type": "string"}}, "required": ["instruction"]}},
    {"name": "send_recap", "description": "Renvoyer les 3 miniatures actuelles + titre + description (dernier check avant publication).",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "publish", "description": "Proposer la publication (titre, description, miniature) : affiche le bouton de confirmation.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "chapters", "description": "Chapitres : show = les afficher (avec bouton YouTube), retime = recaler les timecodes sur le SRT, "
     "regenerate = refaire le chapitrage, into_description = les mettre dans la description avant publication.",
     "input_schema": {"type": "object", "properties": {"action": {"type": "string", "enum": ["show", "retime", "regenerate", "into_description"]}},
                      "required": ["action"]}},
    {"name": "badge", "description": "Poser le badge « PART n » sur la miniature YouTube ACTUELLE d'une vidéo DÉJÀ EN LIGNE (pas l'épisode en cours de préparation : set_part) : "
     "aperçu + bouton de validation. Trouve l'id dans la liste des vidéos récentes.",
     "input_schema": {"type": "object", "properties": {"video_id": {"type": "string"}, "part": {"type": "string"}}, "required": ["video_id", "part"]}},
    {"name": "thumbnail_feedback", "description": "Retour de mise en page sur une miniature qui demande de retoucher le template (pas un simple "
     "réglage) : prépare la demande pour Claude Code avec ses captures, et affiche le bouton de confirmation.",
     "input_schema": {"type": "object", "properties": {"feedback": {"type": "string", "description": "le retour complet de Loïc, reformulé clairement"}},
                      "required": ["feedback"]}},
    {"name": "propose_claude_code", "description": "Faire coder quelque chose (nouvelle fonction, bug, comportement différent) : envoie à Loïc une "
     "demande complète à coller dans sa session Claude (le bot y ajoute les erreurs du serveur), avec un bouton de secours "
     "pour la faire coder par le bot (payant).",
     "input_schema": {"type": "object", "properties": {"request": {"type": "string", "description": "demande complète et autonome : ce que Loïc veut, ce qu'il a vu (messages, erreurs exactes), épisode / reel / post concerné, comportement attendu"}},
                      "required": ["request"]}},
    {"name": "reels_propose", "description": "Proposer 10 moments pour des reels (dernier épisode, ou la vidéo donnée).",
     "input_schema": {"type": "object", "properties": {"video": {"type": "string", "description": "lien ou id YouTube (facultatif)"}}}},
    {"name": "reels_select", "description": "Monter les moments choisis (numéros de la liste des reels).",
     "input_schema": {"type": "object", "properties": {"numbers": {"type": "array", "items": {"type": "integer"}}}, "required": ["numbers"]}},
    {"name": "reel_adjust", "description": "Retoucher un reel déjà monté puis le refaire : décaler le début / la fin (secondes, "
     "cumulé avec les retouches d'avant), enlever une phrase exacte, ou remettre les phrases enlevées (uncut).",
     "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}, "start_shift": {"type": "number"},
                                                       "end_shift": {"type": "number"}, "cut": {"type": "string"},
                                                       "uncut": {"type": "boolean"}}, "required": ["n"]}},
    {"name": "reel_subtitles", "description": "Retour de Loïc sur les SOUS-TITRES d'un reel monté (mot ou nom faux, sous-titre "
     "bizarre à un endroit, mise en page) : Claude relit le reel, corrige les mots visés, et seuls les sous-titres sont refaits.",
     "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}, "feedback": {"type": "string",
                      "description": "son retour sur ce reel, tel quel"}}, "required": ["n", "feedback"]}},
    {"name": "reel_validate", "description": "Valider le reel n (étape 1 ; rien n'est rangé avant que tous les reels "
                                         "soient validés ou jetés). instagram = true / false : en feed Instagram ou "
                                         "seulement TikTok + Shorts ; sur un reel déjà rangé, le déplace.",
     "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}, "instagram": {"type": "boolean"}},
                      "required": ["n"]}},
    {"name": "reels_cover_search", "description": "Chercher de meilleures photos pour les COVERS (miniatures) des reels "
                                                 "(« trouve de meilleurs screenshots pour les miniatures, garde la 8 ») : "
                                                 "nums = les reels à refaire (pas ceux qu'il garde). Différent des "
                                                 "miniatures de l'épisode YouTube.",
     "input_schema": {"type": "object", "properties": {"nums": {"type": "array", "items": {"type": "integer"}},
                                                       "want": {"type": "string", "description": "ce que Loïc veut sur "
                                                                "la photo, ses mots (« bouche fermée », « qu'elle sourie »)"}}}},
    {"name": "reel_undrop", "description": "Annuler « jeter » sur le reel n (jeté par erreur, « reviens en arrière ») : "
                                          "il revient à valider, avec le même fichier.",
     "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}},
    {"name": "reels_file", "description": "Ranger les reels validés (covers, Drive, ClickUp). feed = numéros qui vont "
                                         "aussi sur Instagram, dans l'ordre de publication (« le 2 et le 5 en feed, "
                                         "range »). Les autres vont sur TikTok + Shorts seulement.",
     "input_schema": {"type": "object", "properties": {"feed": {"type": "array", "items": {"type": "integer"}}}}},
    {"name": "guest_instagram", "description": "Enregistrer l'Instagram d'un guest (« l'insta de Kiera c'est "
                                              "@kierabrunton », « elle n'a pas d'insta » = handle « none »). Sert au @ "
                                              "dans la légende et à l'invitation collab.",
     "input_schema": {"type": "object", "properties": {"handle": {"type": "string"}, "guest": {"type": "string",
                      "description": "nom complet du guest ; vide = le guest en cours"}}, "required": ["handle"]}},
    {"name": "instagram_collab", "description": "Comptes Instagram collaborateurs EN PLUS du @ du guest et de "
                                               "@mariusiepure (« ajoute @xxx comme collaborateur », « retire @xxx des "
                                               "collabs »). Invitation collab sur les posts Instagram pas encore publiés "
                                               "(reels feed, carrousels) + « @guest & @xxx on … » dans les légendes des "
                                               "reels (ClickUp mis à jour). Ne remplace jamais le @ du guest "
                                               "(guest_instagram pour ça).",
     "input_schema": {"type": "object", "properties": {
         "add": {"type": "array", "items": {"type": "string"}, "description": "@ à ajouter"},
         "remove": {"type": "array", "items": {"type": "string"}, "description": "@ à retirer"},
         "scope": {"type": "string", "enum": ["episode", "guest"],
                   "description": "episode (défaut) = cet épisode seulement ; guest = tous les épisodes de ce guest"},
         "video": {"type": "string", "description": "lien / id de l'épisode ; vide = l'épisode en cours"}}}},
    {"name": "covers_ok", "description": "Loïc VALIDE des covers de reels (« je valide les covers », « cover 3 ok ») : "
                                        "tâche ClickUp → « ready », ce qui programme le Short YouTube. Sans nums = "
                                        "toutes les covers rangées pas encore validées.",
     "input_schema": {"type": "object", "properties": {"nums": {"type": "array", "items": {"type": "integer"}}}}},
    {"name": "posts_make", "description": "Préparer les CARROUSELS (Key moment, Topics) et STORIES d'un épisode (ce que "
                                        "la tâche ClickUp de l'épisode prévoit) : textes, photos 4K, un aperçu par post "
                                        "dans le fil Stories & carrousels. « fais les carrousels et stories », « refais "
                                        "la story poll ». link = lien YouTube si un autre épisode ; only = seulement ces "
                                        "posts (moment, topics, teaser, poll, rapid, chain, link, ask, qa, quote, atlas).",
     "input_schema": {"type": "object", "properties": {"link": {"type": "string"},
                      "only": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "post_feedback", "description": "Retour de Loïc sur les TEXTES d'UN carrousel ou d'UNE story déjà en aperçu (« dans le "
                                            "topics, change le titre 3 », « la story poll : question trop longue », "
                                            "« autre photo pour la citation »). key = moment, topics, poll, … ; "
                                            "photos=true s'il veut d'autres photos partout (une slide précise = post_photos) ; feedback = sa demande telle quelle. "
                                            "Key moment : les textes restent sur le moment ACTUEL ; changer de moment = post_moment_choices. "
                                            "Monter / descendre le texte d'une story = post_text_move, le texte plus grand / plus petit = post_text_size, "
                                            "pas cet outil (il réécrit les mots).",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"}, "feedback": {"type": "string"},
                      "photos": {"type": "boolean"}}, "required": ["key"]}},
    {"name": "post_photos", "description": "Prendre une AUTRE PHOTO (autre moment de la vidéo) pour certaines slides d'un carrousel (ou d'une story) sans "
                                          "toucher aux autres : « slide 3 autre photo », « topics slide 5 un plan large », "
                                          "« key moment slide 2 en bas, prends vers 33:50 ». key = moment / topics / "
                                          "poll…; slides = numéros (vide = toutes) ; part = haut | bas (Key moment : 2 "
                                          "photos par slide) ; at = moment voulu « mm:ss » ; who = guest | marius | both "
                                          "(les deux) | wide (plan large) ; size = smaller | bigger = une autre photo où le visage est plus "
                                          "petit / plus grand. S'il veut GARDER la photo (« garde-la », « même photo ») "
                                          "et juste zoomer / dézoomer / la déplacer : post_zoom, pas cet outil. Pour une story à 2 photos, part = gauche/haut (1re) ou droite/bas "
                                          "(2e) : The Chain = guest précédent à gauche, guest à droite ; Question / "
                                          "réponse = Marius en haut, guest en bas. Ne touche jamais aux textes.",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"},
                      "slides": {"type": "array", "items": {"type": "integer"}}, "part": {"type": "string"},
                      "at": {"type": "string"}, "who": {"type": "string"},
                      "size": {"type": "string", "enum": ["smaller", "bigger"]}}, "required": ["key"]}},
    {"name": "post_photo_choices", "description": "Envoyer une SÉLECTION de 8 à 10 photos candidates numérotées (album, "
                                                 "avec timecode) pour UNE slide, prises à des moments variés de tout "
                                                 "l'épisode, même cadrage / même personne que la slide, sourires d'abord : "
                                                 "« envoie-moi une sélection de photos pour la slide 1 du topics », « des "
                                                 "choix pour la story poll ». Ne change rien : Loïc choisit ensuite "
                                                 "(post_photo_pick). key / slides (une seule) / part comme post_photos ; "
                                                 "who = guest | marius | both | wide pour un autre type de plan ; want = "
                                                 "ce qu'il cherche en plus (« elle rit », « regard caméra ») ; link = lien "
                                                 "YouTube si un autre épisode. The Chain : part=gauche = photos du guest précédent (fin de SON épisode), "
                                                 "part=droite = le guest de cet épisode.",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"},
                      "slides": {"type": "array", "items": {"type": "integer"}}, "part": {"type": "string"},
                      "who": {"type": "string"}, "want": {"type": "string"}, "link": {"type": "string"}},
                      "required": ["key"]}},
    {"name": "post_photo_pick", "description": "Poser la photo n° choice de la DERNIÈRE sélection envoyée (post_photo_choices) "
                                              "sur sa slide : « la 4 », « slide 1 : la 4 », « prends la 7 ». Ne touche ni "
                                              "aux textes ni aux autres slides, renvoie l'aperçu. slide / part = seulement "
                                              "si plusieurs sélections sont en cours pour ce post.",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"}, "choice": {"type": "integer"},
                      "slide": {"type": "integer"}, "part": {"type": "string"}}, "required": ["key", "choice"]}},
    {"name": "post_moment_choices", "description": "« Autre key moment » / « change de moment » / « un autre passage » : envoie la LISTE "
                                                  "numérotée de 6 à 8 moments candidats (timecode, angle, phrase exacte du guest), "
                                                  "sans rien refaire. Hors actuel, refusés et reels rangés. Jamais post_feedback pour "
                                                  "changer de moment.",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}}},
    {"name": "post_moment_pick", "description": "Loïc choisit le moment n° choice de la DERNIÈRE liste (post_moment_choices) : « le 3 », "
                                               "« prends le 5 ». Le moment actuel est refusé pour de bon, puis textes + photos + "
                                               "légende du Key moment sont refaits sur ce passage (même date ClickUp). "
                                               "PASSAGE DONNÉ PAR LOÏC (hors liste) : start + end à la place de choice, chacun = un timecode "
                                               "(« 12:03 ») OU les mots exacts par lesquels le passage commence / finit "
                                               "(« Walter Laird's book » … « Definitely. »). Les deux sont obligatoires ensemble.",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"}, "choice": {"type": "integer"},
                      "start": {"type": "string"}, "end": {"type": "string"}}}},
    {"name": "post_zoom", "description": "GARDER la même photo et changer seulement son cadrage : « moins zoomé », "
                                        "« dézoome », « recule », « plus serré », ou « reprends la photo d'avant ». "
                                        "factor < 1 = plus large (0.8 = un peu, 0.65 = beaucoup ; le décor autour est "
                                        "généré), > 1 = plus serré (1.25) ; previous=true = revenir à la photo précédente ; "
                                        "« plus bas / plus haut / plus à gauche / à droite », « descends-la » = déplacer "
                                        "la photo dans son cadre : shift_y > 0 = la photo descend (< 0 monte), shift_x > 0 "
                                        "= vers la droite (< 0 gauche), en fraction du cadre (0.05 = un peu, 0.1 = net, "
                                        "0.2 = beaucoup ; le décor découvert est généré). The Chain et Question / réponse "
                                        "alignent déjà les yeux des deux photos tout seuls. "
                                        "Mêmes key / slides / part que post_photos (The Chain : part droite = le guest, "
                                        "gauche = le guest précédent). Ne change ni la photo ni les textes.",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"},
                      "slides": {"type": "array", "items": {"type": "integer"}}, "part": {"type": "string"},
                      "factor": {"type": "number"}, "previous": {"type": "boolean"},
                      "shift_x": {"type": "number"}, "shift_y": {"type": "number"}}, "required": ["key"]}},
    {"name": "post_text_move", "description": "Déplacer le BLOC DE TEXTE d'une story (The Chain, Poll, Rapid fire, Ask the "
                                             "next guest, Atlas) vers le haut ou le bas, mêmes textes et mêmes photos, "
                                             "la zone du sticker suit : « monte le texte », « remonte le bloc au-dessus "
                                             "de her plan », « descends le texte », « plus de place pour le sticker ». "
                                             "dy en px sur la story 1080×1920 : < 0 = monte (-60 = un peu, -120 = net, "
                                             "-200 = beaucoup), > 0 = descend ; ça s'ajoute au réglage actuel. "
                                             "reset=true = remettre à la place d'origine. key = chain, poll, rapid, ask, atlas. "
                                             "part=bas = SEULEMENT la ligne du bas (« Her plan B… link in bio. », le pied "
                                             "sous le sticker), le bloc au-dessus ne bouge pas ; part=haut (ou rien) = "
                                             "le bloc du haut seul. Les deux peuvent se combiner en deux appels.",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"}, "dy": {"type": "number"},
                      "reset": {"type": "boolean"}, "part": {"type": "string", "enum": ["haut", "bas"]}},
                      "required": ["key"]}},
    {"name": "post_text_size", "description": "TAILLE du texte d'une story (The Chain, Poll, Rapid fire, Ask the next guest, "
                                             "Atlas), mêmes MOTS et mêmes photos : « plus grand le texte de la question », "
                                             "« texte plus gros », « écris plus petit ». factor multiplie la taille actuelle "
                                             "(1.15 = un peu, 1.3 = nettement, 1.5 = beaucoup ; 0.87 = plus petit). "
                                             "part=question = la ligne de la question seule ; part=bas = SEULEMENT la phrase du bas (« Tap the link… » / « link in bio », "
                                             "2x plus petit = factor 0.5) ; rien = tout le bloc. "
                                             "reset=true = taille d'origine. JAMAIS post_feedback pour une taille : "
                                             "il réécrirait les mots.",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"}, "factor": {"type": "number"},
                      "part": {"type": "string", "enum": ["question", "bas", "tout"]}, "reset": {"type": "boolean"}},
                      "required": ["key"]}},
    {"name": "post_publish_now", "description": "PUBLIER TOUT DE SUITE un carrousel / une story VALIDÉ(E) (« publie maintenant », "
                                               "« je suis en retard, sors-le »). L'heure prévue devient maintenant (ClickUp aussi) : "
                                               "Instagram par l'API (collab incluse) ou fichiers à poster à la main, brouillon TikTok "
                                               "pour les carrousels. Ne republie jamais un post déjà sorti. À appeler directement, "
                                               "sans passer par Claude Code. youtube=true : envoie aussi à Loïc les images + le texte à poster "
                                               "sur YouTube Community (pas d'API, il poste à la main) ; instagram=false : seulement "
                                               "YouTube (carrousel déjà publié sur Instagram).",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string", "description": "moment, topics, poll, qa…"},
                                                       "youtube": {"type": "boolean"}, "instagram": {"type": "boolean"}},
                      "required": ["key"]}},
    {"name": "planning_list", "description": "Le calendrier ClickUp de TOUS les posts (Instagram, TikTok, Shorts, Community…) : "
                                            "une ligne par tâche « id · nom · statut · date ». À appeler avant de changer "
                                            "quoi que ce soit (seuls les carrousels / stories se changent ici).",
     "input_schema": {"type": "object", "properties": {"days": {"type": "integer"}, "posted": {"type": "boolean"}}}},
    {"name": "planning_change", "description": "Changer UNE tâche du calendrier : son type (« remplace la Poll du 4.11 "
                                              "par un Rapid fire » → new_type rapid) et/ou sa date-heure (« décale à 11h », "
                                              "« jeudi 19h » → when « 5.11 19h » ou « 11h »). Un nouveau type remet la tâche "
                                              "en « to generate » et le bot refait le contenu pour validation. Jamais sur "
                                              "une tâche posted. Types : moment, topics, teaser, poll, rapid, chain, link, "
                                              "ask, qa, quote, atlas.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}, "new_type": {"type": "string"},
                      "when": {"type": "string"}}, "required": ["task_id"]}},
    {"name": "planning_add", "description": "AJOUTER un carrousel / une story au calendrier : type, when (« 6.11 19h »), "
                                           "like_task_id = une tâche du même épisode (pour le libellé et l'épisode), "
                                           "sinon label (« Ep Nov 3 »).",
     "input_schema": {"type": "object", "properties": {"type": {"type": "string"}, "when": {"type": "string"},
                      "like_task_id": {"type": "string"}, "label": {"type": "string"}}, "required": ["type", "when"]}},
    {"name": "planning_remove", "description": "RETIRER une tâche du calendrier (seulement si Loïc le demande "
                                              "clairement ; jamais une tâche posted ; récupérable 30 jours dans ClickUp).",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
    {"name": "posts_validate", "description": "Loïc VALIDE des carrousels / stories en aperçu (« ok pour le key moment », "
                                             "« je valide tout ») : Drive + ClickUp « ready », publication à l'heure "
                                             "prévue. keys vides = tous les aperçus en attente.",
     "input_schema": {"type": "object", "properties": {"keys": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "posts_status", "description": "Où en sont les carrousels / stories (aperçus, validés, publiés, date de "
                                           "publication prévue, dossier Drive des validés).",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "posts_show", "description": "RENVOYER tel quel, sans rien refaire, un ou plusieurs carrousels / stories "
                                         "(« renvoie-moi topics », « remontre la story poll »), en attente ou déjà "
                                         "validés / programmés : images finales (celles du Drive si validé) + textes, "
                                         "statut et programmation inchangés. keys = moment, topics, teaser, poll, rapid, "
                                         "chain, link, ask, qa, quote, atlas (vide = tous) ; link = l'épisode si ce "
                                         "n'est pas le dernier travaillé (lien ou id YouTube).",
     "input_schema": {"type": "object", "properties": {"keys": {"type": "array", "items": {"type": "string"}},
                                                       "link": {"type": "string"}}}},
    {"name": "youtube_community", "description": "Posts YOUTUBE COMMUNITY de l'épisode (tâches ClickUp « YouTube Community "
                                                 "· New episode tomorrow / Poll / World Atlas »). Le bot les écrit tout seul 3 "
                                                 "jours avant ; ici : kind = tomorrow | poll | atlas ; feedback = retour de Loïc "
                                                 "sur le texte (« plus court », « autre question ») → réécrit et renvoyé pour "
                                                 "validation ; show=true = renvoyer tel quel ; unvalidate=true = annuler une validation "
                                                 "(« c'est pas ça », « il l'a planifié par erreur »). guest / link si ce n'est pas "
                                                 "l'épisode en cours. Le SONDAGE a une IMAGE carrée (photo 4K du guest + la "
                                                 "question) : image=true + feedback = refaire l'image avec une autre photo selon "
                                                 "le retour (« plus souriante », « regard caméra ») ; photos=true = sélection de "
                                                 "10 photos numérotées (feedback = ce qu'il cherche) ; photo=n = poser la n° n de la "
                                                 "sélection (« la 4 »). Une nouvelle question refait l'image toute seule.",
     "input_schema": {"type": "object", "properties": {"kind": {"type": "string", "enum": ["tomorrow", "poll", "atlas"]},
                                                       "feedback": {"type": "string"}, "guest": {"type": "string"},
                                                       "link": {"type": "string"}, "show": {"type": "boolean"},
                                                       "unvalidate": {"type": "boolean"}, "image": {"type": "boolean"},
                                                       "photos": {"type": "boolean"}, "photo": {"type": "integer"}},
                      "required": ["kind"]}},
    {"name": "teaser_make", "description": "TEASER de l'épisode : 4-5 moments clés courts montés ensemble comme des reels "
                                           "(sous-titres v3) + écran de fin « Episode out now », envoyé dans le fil Reels. "
                                           "feedback = le retour de Loïc sur le teaser déjà monté (« remplace le moment 3 », "
                                           "« mets le 2 en premier », « plus court ») : les moments gardés ne sont pas "
                                           "refaits. same=true = mêmes moments remontés. link = l'épisode si ce n'est pas "
                                           "celui en cours.",
     "input_schema": {"type": "object", "properties": {"link": {"type": "string"}, "feedback": {"type": "string"},
                                                       "same": {"type": "boolean"}}}},
    {"name": "teaser_show", "description": "Renvoyer le teaser déjà monté, tel quel.",
     "input_schema": {"type": "object", "properties": {"link": {"type": "string"}}}},
    {"name": "tiktok_draft", "description": "Envoyer tout de suite le reel n en brouillon TikTok (boîte du compte, jamais publié) "
                                            "+ UN message avec la cover et la légende à copier. link = l'épisode si ce n'est pas celui en cours.",
     "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}, "link": {"type": "string"}},
                      "required": ["n"]}},
    {"name": "transcript_search", "description": "Ce qui a été DIT dans un épisode (la transcription SRT) : query = mots ou "
                                                 "phrase à chercher (« chicken », « plan B ») → les passages avec leur "
                                                 "timecode et le contexte ; ou at = « 34:12 » pour lire ce moment. guest "
                                                 "(« Oti », « Oti P2 ») ou link si ce n'est pas l'épisode en cours. Pour "
                                                 "répondre à une question sur un texte, un reel, une citation, un chapitre.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "at": {"type": "string"},
                                                       "guest": {"type": "string"}, "link": {"type": "string"}}}},
    {"name": "post_texts", "description": "Les TEXTES exacts d'un carrousel / d'une story (ce qui est écrit sur les images, "
                                          "légende, sticker, date) : à lire avant de répondre à une question sur un "
                                          "post. keys = moment, topics, teaser, poll, rapid, chain, link, ask, qa, "
                                          "quote, atlas (vide = tous).",
     "input_schema": {"type": "object", "properties": {"keys": {"type": "array", "items": {"type": "string"}},
                                                       "guest": {"type": "string"}, "link": {"type": "string"}}}},
    {"name": "shorts_plan", "description": "Montrer quand chaque reel rangé sortira en Short YouTube (plan + bouton "
                                          "« Programmer »). « on en est où des Shorts », « montre le planning YouTube ».",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "shorts_schedule", "description": "PROGRAMMER les Shorts YouTube des reels rangés (envoi en privé, YouTube "
                                              "publie tout seul à l'heure dite). Seulement si Loïc le demande "
                                              "(« programme les shorts », « short 2 le 4.11 à 19h »). dates = numéro "
                                              "du reel → sa date/heure telle qu'il l'a dite (« 4.11 19h », "
                                              "« 2026-11-04 19:00 »), heure de Londres ; les autres suivent ClickUp "
                                              "ou le prochain jour libre.",
     "input_schema": {"type": "object", "properties": {"dates": {"type": "object",
                                                                 "additionalProperties": {"type": "string"}}}}},
    {"name": "reel_drop", "description": "Jeter le reel n.",
     "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}},
    {"name": "teaser_captions", "description": "Réécrire les TEXTES du reel TEASER (légende Instagram, TikTok, titre "
                                              "et description du Short) en mode teaser : « l'épisode est out now », "
                                              "dans le style des teasers précédents et de la description YouTube. "
                                              "Met à jour le Short (encore privé), ClickUp et la future publication "
                                              "Instagram. feedback = ce que Loïc veut changer dans ces textes.",
     "input_schema": {"type": "object", "properties": {"feedback": {"type": "string"}, "n": {"type": "integer"},
                                                       "guest": {"type": "string"}}}},
    {"name": "teaser_file", "description": "Le TEASER monté par Loïc lui-même, mis sur Google Drive : link = le lien de "
                                          "partage du fichier (drive.google.com/file/d/…). Le bot le télécharge, en fait "
                                          "un reel de l'épisode rangé sur la tâche ClickUp « Reel teaser » (cover, "
                                          "légendes, Drive), puis publication Instagram + Short à l'heure de la tâche "
                                          "après « Cover OK ». Sans lien : lui dire de partager le fichier « tous les "
                                          "utilisateurs disposant du lien » et de coller le lien (le bot ne voit pas ses "
                                          "fichiers à lui dans le Drive).",
     "input_schema": {"type": "object", "properties": {"link": {"type": "string"}, "guest": {"type": "string"}}}},
    {"name": "reel_covers_name", "description": "Le NOM ET PRÉNOM du guest affiché SOUS la phrase des covers de reels "
                                                "(pas un nom dans l'accroche) : show=false = l'enlever, true = le remettre. "
                                                "Refait TOUTES les covers de l'épisode avec la même photo, le même cadrage et "
                                                "la même accroche, validations gardées, Drive (mêmes liens) + ClickUp à jour. "
                                                "everywhere=true = aussi pour tous les épisodes à venir.",
     "input_schema": {"type": "object", "properties": {"show": {"type": "boolean"}, "everywhere": {"type": "boolean"}}}},
    {"name": "reel_cover", "description": "Refaire la cover (miniature) du reel n : autre photo (photo = numéro, ou "
                                          "« next » pour la suivante) et/ou autre accroche (small = petits mots, big = "
                                          "mot(s) en très gros, gold = dernier(s) mot(s) en or italique ; uniquement des "
                                          "mots dits dans le reel, dans l'ordre) et/ou zoom sur la tête (zoom = facteur, "
                                          "0.6 à 1.5 : au-dessus de 1 = plus serré (« zoom x1.25 »), en dessous = plus large (« trop zoomé » → 0.8) ; 1 = cadrage normal ; gardé pour cette photo). "
                                          "Si le reel est validé, Drive et ClickUp sont mis à jour. Reel DÉJÀ PUBLIÉ : "
                                          "marche aussi, mais seule l'IMAGE est refaite (même photo, même cadrage par "
                                          "défaut) et envoyée à Loïc pour qu'il la remplace à la main ; publication, "
                                          "Drive, ClickUp et statut ne bougent pas. Ensuite seulement, si Loïc le "
                                          "demande (« mets-la sur Drive et ClickUp ») : files=true. exact=true quand "
                                          "Loïc IMPOSE des mots non dits tels quels (ex. « dry ice » au lieu de « dry "
                                          "eyes ») : ses mots sont pris tels quels.",
     "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}, "photo": {"type": ["integer", "string"]},
                                                       "small": {"type": "string"}, "big": {"type": "string"},
                                                       "gold": {"type": "string"}, "zoom": {"type": "number"},
                                                       "exact": {"type": "boolean"}, "files": {"type": "boolean"}},
                     "required": ["n"]}},
    {"name": "reels_show", "description": "RENVOYER / REMONTRER / RÉAFFICHER des reels tels quels, sans rien refaire "
                                         "(« renvoie-moi les reels », « remontre-moi le 1, 2, 3 », « je veux les revoir »). "
                                         "Sans liste = tous les reels validés ou à valider. Instantané.",
     "input_schema": {"type": "object", "properties": {"nums": {"type": "array", "items": {"type": "integer"}}}}},
    {"name": "episode_close", "description": "TERMINER un épisode que Loïc a fini / publié lui-même (« marque l'épisode "
                                           "comme fait / publié », « j'ai tout posté à la main », « on passe au suivant ») : "
                                           "bouton de confirmation, puis reels non validés mis de côté, posts marqués "
                                           "publiés, messages effacés des fils. link = lien / ID YouTube, sinon l'épisode actif.",
     "input_schema": {"type": "object", "properties": {"link": {"type": "string"}}}},
    {"name": "reels_reframe", "description": "RECADRER des reels en attente (« recrop », « refais le cadrage », « le plan "
                                            "large n'est pas en split screen », « on voit le décor et pas la guest ») : "
                                            "l'image est refaite avec les règles de cadrage actuelles (plan large = écran "
                                            "partagé guest en haut / Marius en bas), son, durée et sous-titres gardés. "
                                            "Sans liste = tous les reels en attente.",
     "input_schema": {"type": "object", "properties": {"nums": {"type": "array", "items": {"type": "integer"}}}}},
    {"name": "reels_stop", "description": "Annuler les reels en attente d'être refaits (« non refais pas », « arrête », "
                                         "« annule ») : ils gardent leur version actuelle.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "reels_resend", "description": "REFAIRE (remonter à nouveau) des reels avec les règles actuelles, seulement si "
                                            "Loïc demande de les REFAIRE / remonter / appliquer les nouvelles règles. Pour "
                                            "juste les revoir : reels_show. Sans liste = tous les reels cochés.",
     "input_schema": {"type": "object", "properties": {"nums": {"type": "array", "items": {"type": "integer"}}}}},
    {"name": "start_episode", "description": "Traiter une vidéo précise (lien ou id YouTube) comme nouvel épisode.",
     "input_schema": {"type": "object", "properties": {"video": {"type": "string"}}, "required": ["video"]}},
    {"name": "scan_youtube", "description": "Vérifier tout de suite YouTube (nouvelles vidéos non répertoriées) et le dossier Drive des SRT.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "costs", "description": "Dépenses estimées de l'IA (par tâche et par modèle).",
     "input_schema": {"type": "object", "properties": {"days": {"type": "number", "description": "1 = dernières 24 h, 7, 30…"}}}},
    {"name": "health_check", "description": "Lancer le test complet de l'installation (YouTube, téléchargement, Drive, IA…). Résultat envoyé à la fin.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "reupload_choice", "description": "Réponse de Loïc à la question « nouvelle version d'un épisode déjà travaillé ? » "
     "(vidéo remise en ligne, même titre ou même durée). Étape 1 : new = utiliser la nouvelle (V2), old = garder l'ancienne (V1), "
     "different = deux épisodes différents. Étape 2 (après new) : keep = reprendre miniatures / titre / description / chapitres "
     "de la V1, regen = tout regénérer sur la V2. Seulement quand cette question est en attente.",
     "input_schema": {"type": "object", "properties": {"choice": {"type": "string", "enum": ["new", "old", "different", "keep", "regen"]}},
                      "required": ["choice"]}},
]


def _block(b) -> dict:
    """An assistant content block, as it must be sent back in the next request."""
    t = getattr(b, "type", "")
    if t == "text":
        return {"type": "text", "text": b.text}
    if t == "tool_use":
        return {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}
    return b.model_dump(exclude_none=True)   # thinking / redacted_thinking: passed back untouched


CLAIMS = re.compile(r"arrière-plan|je (re)?lance|je mets|je refais|je cherche|je renvoie|je range|je te renvoie|"
                    r"c'est lancé|je m'en occupe|je passe à", re.I)


CACHE_1H = {"type": "ephemeral", "ttl": "1h"}


def cached_tools() -> list[dict]:
    """Prompt caching (Loïc 04.11, Console: « cache hit rate is low, up to 32 % of the API spend »): the ~10k tokens
    of tool definitions never change between messages → one 1-hour breakpoint on the last tool."""
    tools = [dict(t) for t in TOOLS]
    tools[-1]["cache_control"] = CACHE_1H
    return tools


def cached_system(context: str) -> list[dict]:
    """The fixed instructions (cached 1 h, read at 5 % of the price) and the « État actuel » that changes with every
    message, after the breakpoint. The tool loop's own steps reuse the whole conversation (top-level automatic cache)."""
    head, _, tail = SYSTEM.partition("{context}")
    return [{"type": "text", "text": head, "cache_control": CACHE_1H},
            {"type": "text", "text": (context or "—") + tail}]


NO_CACHE = {"off": False}


def _create(llm, model, system, tools, messages):
    """One step of the tool loop with caching; if the API ever refuses the cache fields, the chat keeps working
    without them (plain system text, plain tools) and caching stays off until the next restart."""
    if not NO_CACHE["off"]:
        try:
            return llm.create("discussion", model=model, max_tokens=1200, system=system, tools=tools,
                              messages=messages, extra_body={"cache_control": {"type": "ephemeral"}})
        except anthropic.BadRequestError as e:
            if "cache" not in str(e).lower() and "ttl" not in str(e).lower():
                raise
            NO_CACHE["off"] = True
    plain = "".join(b["text"] for b in system) if isinstance(system, list) else system
    return llm.create("discussion", model=model, max_tokens=1200, system=plain, tools=TOOLS, messages=messages)


async def converse(llm, model: str, context: str, history: list[dict], user_content, handlers: dict,
                   max_steps: int = 8) -> tuple[str, list[str]]:
    """Runs the tool loop. Returns (final text for Loïc, list of actions done)."""
    system = cached_system(context)
    tools = cached_tools()
    messages = list(history) + [{"role": "user", "content": user_content}]
    actions: list[str] = []
    text = ""
    nudged = False
    for _ in range(max_steps):
        msg = await asyncio.to_thread(_create, llm, model, system, tools, messages)
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
        uses = [b for b in msg.content if getattr(b, "type", "") == "tool_use"]
        if not uses and not actions and not nudged and CLAIMS.search(text):
            # it says it launched something but called no tool (it copied an earlier answer): make it act for real
            nudged = True
            messages.append({"role": "assistant", "content": text or "…"})
            messages.append({"role": "user", "content": "(note du système, pas de Loïc) Tu viens d'annoncer une action "
                             "sans appeler aucun outil : rien n'est lancé. Appelle maintenant l'outil qui la fait, puis "
                             "réponds. Si aucun outil ne peut la faire, dis-le honnêtement."})
            continue
        if not uses:
            return text, actions
        messages.append({"role": "assistant", "content": [_block(b) for b in msg.content]})
        results = []
        for u in uses:
            fn = handlers.get(u.name)
            try:
                out = await fn(**(u.input or {})) if fn else f"outil inconnu : {u.name}"
            except Exception as e:  # noqa: BLE001
                out = f"ERREUR : {e}"
            actions.append(f"{u.name}({json.dumps(u.input, ensure_ascii=False)[:150]}) → {str(out)[:150]}")
            results.append({"type": "tool_result", "tool_use_id": u.id, "content": str(out)[:6000]})
        messages.append({"role": "user", "content": results})
    return text or "C'est lancé.", actions


# ---------------------------------------------------------------- conversation memory
def clean(text: str) -> str:
    """Bot messages are Telegram HTML: keep the words only."""
    t = re.sub(r"<[^>]+>", "", text or "")
    for a, b in (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"), ("&quot;", '"'), ("&#x27;", "'")):
        t = t.replace(a, b)
    return t.strip()


class Memory:
    """The whole chat as the model sees it: Loïc's messages, and everything the bot posted (merged per turn)."""

    def __init__(self, reg, key: str = "convo", keep: int = 12):   # Loïc 16.11: 12 (cost; was 30)
        self.reg, self.key, self.keep = reg, key, keep

    def _list(self) -> list[dict]:
        return self.reg.data.setdefault(self.key, [])

    def add(self, role: str, text: str) -> None:
        text = clean(text)[:1500]
        if not text:
            return
        lst = self._list()
        if lst and lst[-1]["role"] == role:
            lst[-1]["content"] = (lst[-1]["content"] + "\n" + text)[-3000:]
        else:
            lst.append({"role": role, "content": text, "t": round(time.time())})
        del lst[:-self.keep]
        self.reg.save()

    def history(self) -> list[dict]:
        """Valid API history: starts with a user turn, ends with an assistant turn (the new message follows)."""
        h = [{"role": m["role"], "content": m["content"]} for m in self._list()]
        while h and h[0]["role"] != "user":
            h.pop(0)
        if h and h[-1]["role"] == "user":
            h.pop()
        return h
