# Limites de puissance : le SMU, pas l'EC

Le 5800H (Cezanne) expose ses limites par deux interfaces :

- **lecture** : `/sys/kernel/ryzen_smu_drv/pm_table`, 2 372 octets de
  `float32`, avec 9 limites et 9 valeurs live en un seul `read()` ;
- **écriture** : `ryzenadj`, qui envoie des commandes à la mailbox MP1 du SMU.

omenctl lit la première et appelle le second. Il n'écrit jamais dans l'EC pour
ça — et c'est mesuré, pas supposé : voir le résultat négatif dans
[`ec-map.md`](ec-map.md#résultat-négatif--les-limites-de-puissance-ne-sont-pas-dans-lec).

## Les profils, en chiffres

Les valeurs ci-dessous sont les cibles que les profils écrivent. Les unités de
`ryzenadj` sont des mW ; les fréquences, des kHz.

| Profil | STAPM | PPT fast | PPT slow | PPT APU | Tctl | Fréq. max | dGPU |
|---|---:|---:|---:|---:|---:|---:|---|
| `ac` | 28 W | 36 W | 28 W | 22 W | 85 °C | 4,47 GHz | 500–1800 MHz |
| `perf` | 54 W | 65 W | 54 W | 42 W | 90 °C | 4,47 GHz | 500–2100 MHz |
| `battery` | 15 W | 18 W | 15 W | 15 W | 65 °C | 2,4 GHz | 0–400 MHz |
| `quiet` | profil `ac` ou `battery` | | | | | boost CPU off (plafond 3,2 GHz) | idem |
| `eco` | profil `battery`, même sur secteur | | | | | 2,4 GHz | 0–400 MHz |

Le mode `auto` suit la source : `ac` sur secteur, `battery` sur pile. `quiet`
prend la même enveloppe que `auto` mais coupe le boost CPU. `eco` garde
l'enveloppe batterie même branché. Le mode choisi est stocké dans
`/var/lib/omenctl/mode` et survit aux reboots et aux suspends.

Les champs de la table PM utilisés par le watcher :

| Offset | Champ |
|---|---|
| `0x00` | `STAPM LIMIT` |
| `0x08` | `PPT LIMIT FAST` |
| `0x10` | `PPT LIMIT SLOW` |
| `0x18` | `PPT LIMIT APU` |
| `0x40` | `THM LIMIT CORE` (Tctl) |

## Une écriture qui tient, mais pas toute seule

`ryzenadj` écrit, puis omenctl **relit la table PM** et compare. Si une valeur
ne correspond pas, il réessaie une fois, puis sort en erreur. C'est pour ça
qu'un `omenctl profile perf` peut échouer franchement au lieu de dire « ok »
sans preuve.

Les limites tiennent, sauf dans deux cas mesurés :

1. **Quelqu'un écrit `platform_profile`.** L'EC réapplique ses propres limites
   dans la seconde. `omenctl watch` surveille l'attribut avec `inotify` et
   réapplique le mode stocké dès que ça arrive.
2. **Dérive sans rien écrire.** Vu 1 à 2 minutes après une application, et
   après une reprise S3. Invisible pour `inotify`, donc les limites sont
   pollées toutes les secondes. Le profil n'est réappliqué que si les valeurs
   ont réellement bougé.

Détails du watcher :

```
inotify sur /sys/class/platform-profile/platform-profile-0/profile
debounce 0,4 s        # une écriture = MODIFY puis CLOSE_WRITE
poll 1,0 s            # pour la dérive silencieuse
réapplication min 3 s # un EC qui clignote ne doit pas faire tourner la boucle
```

Le daemon de ventilos et le watcher sont deux unités séparées. Le premier
possède `0x2C` / `0x2D`, le second possède les limites SMU. Ils ne se marchent
pas dessus.

## Undervolt : le mur

Le SMU refuse toute la famille OC / Curve Optimizer, **sur les deux OS**. Ce
n'est pas un réglage Linux manquant, ni un module à charger : la commande
n'aboutit pas. Le BIOS expose des menus AMD CBS, mais l'EC HP écrase les
valeurs d'alimentation ; le chemin `\AOD` (SMM) a été testé et est inerte pour
une limite de puissance.

Donc, sur cette machine :

- ✅ écrire STAPM / PPT-fast / PPT-slow / Tctl ;
- ✅ lire ce que le SMU fait ;
- 🔴 undervolt CPU, Curve Optimizer, tension ;
- 🔴 limite de puissance du dGPU (refus du vBIOS, voir [`dgpu.md`](dgpu.md)).

## Ce qui ne donne rien

Deux pistes testées et fermées :

- **`PL4`** lit `0 W` : il n'y a pas de budget package séparé à exploiter.
- **La limite « base concurrent »** lit `0` : pas de levier de ce côté non
  plus.

Sur cette plateforme, le package suit STAPM. Jouer sur les autres champs ne
crée pas de marge.

## Reproduire

```sh
# lire les limites en cours
ryzenadj --info

# le même contenu, brut (float32)
xxd /sys/kernel/ryzen_smu_drv/pm_table | head

# appliquer un profil et vérifier
sudo omenctl profile perf
sudo omenctl status -w
```

Un seul écrivain à la fois : si un autre outil applique des limites en même
temps que `omenctl watch`, vous allez vous bagarrer pour les mêmes champs. Le
watcher va gagner, mais le résultat sera difficile à lire.
