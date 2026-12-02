# Ce que cette machine sait faire — version courte

Le résumé utilisateur de tout ce qui a été mesuré sur mon `15-en1xxx`
(`88D2`, Ryzen 7 5800H, RTX 3070 Mobile). Les détails et les preuves sont dans
les autres pages.

Légende : ✅ possible · 🟡 partiel ou lecture seule · 🔴 refusé.

## En 30 secondes

| Je veux… | Outil | Verdict |
|---|---|---|
| Moins chauffer / moins de bruit | `omenctl` (courbe ventilos) + `ryzenadj` (limites) | ✅ |
| Plus de performance CPU | `ryzenadj` (STAPM / PPT / TDC / EDC) | ✅ (sauf undervolt) |
| Économiser la batterie | profil `eco` / `battery`, verrouillage fréquence dGPU | ✅ |
| Éteindre le GPU dédié | RTD3 / `D3cold` | ✅ (mais pas déterministe) |
| Undervolter le CPU | — | 🔴 refus du SMU |
| Undervolter le GPU | — | 🔴 non exposé (vBIOS) |
| Lire l'EC, les capteurs, les ventilos | `ec_sys`, `hp-wmi`, `omenctl status` | ✅ |
| Changer le RGB du clavier | — | 🔴 |
| Plafonner la charge batterie | BIOS : *Adaptive Battery Extender* (lecture seule depuis l'OS) | 🟡 / 🔴 |
| Modifier ou flasher le BIOS | — | 🔴 |

## CPU et SMU

| Ce que je peux faire | État | Détail |
|---|---|---|
| Écrire STAPM / PPT-fast / PPT-slow / Tctl | ✅ | via `ryzenadj` ; un `platform_profile` les réinitialise → un watcher réapplique le profil (délai minimal de 3 s) |
| Lire ce que fait le SMU | ✅ | table PM : 9 limites + 9 valeurs live en un `read()` |
| Busy % et fréquence par cœur | ✅ | confirmé contre `perf` à moins de 0,3 % |
| Lire les registres SMN et la mailbox SMU | ✅ | `smn`, `mp1_smu_cmd` |
| Écrire via la couche SMU brute | ✅ | `SetStapmLimit`, même chemin que `ryzenadj` |
| Undervolt / Curve Optimizer | 🔴 | le SMU refuse toute la famille OC/CO, sur les deux OS |

Voir [`power-limits.md`](power-limits.md).

## EC et ventilos

| Ce que je peux faire | État | Détail |
|---|---|---|
| Atteindre n'importe quel octet EC | ✅ | `ec_sys`, `hp-wmi`, et un pont ACPI |
| Écrire des registres EC | 🟡 | mesuré **par registre** : certains tiennent, d'autres reviennent en ~100–150 ms, d'autres ne prennent jamais |
| Cartographier l'EC | ✅ | 18 offsets sur 256 changent ; la plupart sont nommés, `0x59` reste une voie de température non identifiée |
| Lire la vitesse des ventilos | ✅ | 4 chemins indépendants, croisés au RPM |
| Contrôler les ventilos | ✅ | `omenctl` (consignes EC + courbe tunée) |
| Lire les températures | ✅ | EC `0x57` / `0x58` ≈ `Tctl` ; `k10temp` |
| Mode performance | 🟡 | `HPCM` lisible ; `OCPC` appartient à l'EC |

⚠️ Le piège mesuré : si l'écrivain meurt sans reset (`kill -9`) ou si l'on
écrit sur une carte non vérifiée, l'EC **ne reprend pas** la main. Les ventilos
se figent. C'est pour ça qu'omenctl a un superviseur, un watchdog et écrit
`255` à l'arrêt. Voir [`safety.md`](safety.md).

Voir [`ec-map.md`](ec-map.md).

## Batterie

| Ce que je peux faire | État | Détail |
|---|---|---|
| Lire la capacité réelle | ✅ | EC `BADC` 70,9 Wh vs `BFCC` ≈ 58–63 Wh ; l'OS ne voit que `BFCC` |
| Lire l'option de charge BIOS | ✅ | *Adaptive Battery Extender* = bit `SHEN` (`0xC5` bit 7) |
| Changer cette option | 🔴 | appartient à l'EC, réaffirmée en moins d'une seconde |
| Arrêter la charge (`MBDC`) | 🟡 | réversible, mais **pas un plafond tenu** (pas de plateau) |
| API `charge_control_*` | 🔴 | absente sur ce modèle |

Voir [`battery.md`](battery.md).

## GPU dédié

| Ce que je peux faire | État | Détail |
|---|---|---|
| Éteindre la carte (RTD3 / `D3cold`) | ✅ | avec le driver, sans VFIO ; ≈ 7 W gagnés ; 20 s après login, mais 2 boots sur 3 |
| Échanger latence ↔ conso | ✅ | 1,75 s au premier réveil, 0,018 s ensuite |
| Verrouiller la fréquence GPU | ✅ | `nvidia-smi --lock-gpu-clocks` ; 80 W → 41 W à 1 000 MHz |
| Verrouiller la fréquence mémoire | ✅ | `nvidia-smi --lock-memory-clocks` |
| Limite de puissance | 🔴 | refus du vBIOS (grisé aussi sous Windows) |
| Offsets de courbe | 🟡 | refusés sous Linux ; mémoire OK sous Windows, cœur sans effet |
| Tension / courbe V/F | 🔴 | non exposée — c'est un *underclock*, pas un *undervolt* |

Voir [`dgpu.md`](dgpu.md).

## Clavier

| Ce que je peux faire | État | Détail |
|---|---|---|
| RGB 4 zones | 🔴 | l'EC publie l'état, mais les écritures ne changent rien |

## Ce qui restera fermé

| Barrière | Pourquoi |
|---|---|
| Flasher / remplacer le BIOS | vérification de signature et restauration par le firmware |
| Undervolt CPU / Curve Optimizer | refus du SMU, sur les deux OS |
| Tension / limite du dGPU | refus du vBIOS |
| RGB du clavier | appartenant à l'EC, lecture seule côté OS |
