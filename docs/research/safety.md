# Le contrat de sécurité des ventilos

Cette page est la plus importante du carnet. Les octets de consigne des
ventilos ne sont pas un réglage comme un autre : c'est un **latch**. Si
l'écrivain disparaît sans écrire `255`, l'EC ne reprend pas la main. Les
ventilos restent figés à la dernière valeur, même si la machine chauffe.

C'est mesuré, pas théorique.

## La mesure du latch

| Arrêt de l'écrivain | Consigne | Ce que fait l'EC |
|---|---|---|
| `nbfc` propre, écrit `255` | `255/255` | reprend la main : les retours bougent seuls, les ventilos montent, `Tctl` redescend |
| `kill -9`, aucun reset | figée à `35/16` | **tient indéfiniment** : 80 s au repos + 15 s de charge 16 threads jusqu'à 79 °C, rien ne bouge |
| reprise S3 | lit `255` au réveil | l'EC a repris pendant la suspend |

Deux conclusions :

1. **Seul un `255` explicite relâche le latch.** Pas un timeout, pas une
   température, pas un `kill -9`.
2. **`ExecStopPost` seul ne suffit pas.** systemd ne l'exécute que pour les
   arrêts qu'il a lui-même initiés. Si le processus meurt tout seul (exception,
   OOM, SIGKILL), il ne tourne pas. C'est pour ça qu'omenctl a deux couches.

## Les deux couches

```
ExecStart=/bin/sh /usr/local/bin/omenctl-run.sh
ExecStopPost=/usr/bin/python3 /usr/local/bin/omenctl reset --raw
```

- **Le wrapper** (`omenctl-run.sh`) survit au daemon. Il lance `omenctl run`,
  attend, puis écrit `255` quoi qu'il arrive. Il charge aussi `ec_sys` avec
  `write_support=1`, parce que rien d'autre ne le fait au boot.
- **`ExecStopPost`** couvre les arrêts initiés par systemd : stop propre,
  watchdog, `systemctl restart`. Le wrapper, lui, meurt avec le cgroup.

Les deux écrivent `255`. C'est volontairement redondant.

## Le contrat, ligne par ligne

| Règle | Pourquoi |
|---|---|
| `255` sur **tous** les chemins de sortie | seul `255` relâche le latch |
| `WatchdogSec=10`, ping à chaque tick | un daemon bloqué ne doit pas garder les ventilos |
| 3 lectures EC ratées → les deux ventilos à 100 % | une lecture ratée ne doit pas ressembler à « froid » |
| 5 écritures EC ratées → sortie, puis `255` | un EC qui ne répond plus ne doit pas laisser le daemon tourner dans le vide |
| 5 écritures **fail-safe** ratées → sortie aussi | sinon le daemon reste vivant avec un latch figé |
| vitesse manuelle honorée à toute température | l'utilisateur a demandé cette vitesse |
| 100 °C → 100 % sur les deux ventilos | dernier recours, même en manuel |
| `reset --raw` **non** filtré par le modèle | la libération d'urgence doit marcher même si le DMI est illisible |
| `Restart=no` | un gouverneur qui échoue rend la main à l'EC et y reste |
| un seul écrivain (`/run/omenctl.lock`) | deux daemons qui écrivent `0x2C` se battent |
| `Conflicts=nbfc_service.service` | un `nbfc` oublié ne doit pas être un second écrivain |

`reset --raw` est le seul chemin qui contourne le filtre de carte. C'est
délibéré : après une expérience de flash ou un DMI cassé, il faut pouvoir
écrire les `255` quand même. Toutes les autres commandes de ventilos restent
filtrées.

## La lecture minimale

Chaque octet lu via `ec_sys` est une transaction ACPI-EC, sous le même verrou
que le kernel. Un dump complet des 256 octets coûte environ **44 ms** ; lire
seulement les 4 octets de consigne / retour et la température GPU coûte environ
**1 ms**. D'où la boucle à 1 Hz qui ne lit que ce qu'il faut, avec des
descripteurs ouverts une fois.

Ce n'est pas de l'optimisation gratuite : moins on tient le verrou EC, moins on
gêne le reste du système.

## Pourquoi les commandes ventilos sont filtrées par carte

Les offsets `0x2C`, `0x2D`, `0x57`, `0x49` et les valeurs `255` / `0x06` sont
mesurés sur `88D2`. Sur une autre OMEN, les mêmes octets peuvent vouloir dire
autre chose. Écrire `255` au mauvais endroit peut être inoffensif… ou figer les
ventilos.

Donc `omenctl` refuse les commandes de ventilos (`fan`, `curve`, `tui`,
`status`, `start` / `stop`, `enable` / `disable`, `restart`, `reset`) si le DMI
ne correspond pas à une carte vérifiée — sauf `reset --raw`, qui doit toujours
pouvoir relâcher le latch. Les commandes `profile`, `boost`, `watch`, `doctor`
et `probe` ne touchent pas la carte des ventilos : elles restent disponibles.

`sudo omenctl probe` est le rapport à joindre pour une nouvelle carte. Il est
en lecture seule et n'écrit ni l'EC, ni le SMU, ni une variable EFI.

## Si tu portes omenctl sur une autre carte

Checklist, dans cet ordre :

1. **Lis avant d'écrire.** Fais un dump, corrèle les octets avec `hwmon` et
   `k10temp`. Ne devine pas.
2. **Trouve la forme de consigne.** `XSS` en % ou `SRP` en krpm ? Les deux ne
   sont pas toujours actives.
3. **Trouve la valeur de relâchement.** Sur cette carte c'est `255` ; vérifie
   la tienne en arrêtant proprement un écrivain connu (`nbfc`) et en regardant
   si l'EC reprend.
4. **Teste le `kill -9`.** C'est le test qui compte. Si les ventilos se figent,
   tu as besoin du wrapper et du watchdog.
5. **Teste la reprise S3.** Les consignes doivent être réécrites au réveil.
6. **Un seul écrivain.** Ne lance jamais Ohman, `nbfc` et `omenctl` en même
   temps sur les ventilos. Ils écrivent les mêmes octets et le résultat n'est
   pas déterministe.
7. **Garde le fail-safe.** Une lecture ratée doit mettre les ventilos à 100 %,
   pas à 0 %.

## Ce qu'il ne faut pas faire

- Ne pas contourner le filtre de carte « juste pour tester ». Utilise `probe`,
  puis mesure.
- Ne pas supprimer le `255` de sortie parce que « l'EC a l'air de reprendre ».
  Le `kill -9` montre le contraire.
- Ne pas lancer deux outils de ventilos simultanément, même brièvement.
- Ne pas laisser un écrivain sans watchdog. Un latch figé ne se voit pas
  forcément tout de suite : la machine peut rester à 79 °C sans que les
  ventilos bougent.
