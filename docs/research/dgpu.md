# Le dGPU : fréquence, sommeil, et ce que ça vaut

La carte est une **RTX 3070 Mobile**, 80 W de TGP, vBIOS `94.04.3D.00.C3`,
driver NVIDIA `615.71.09`, sur une session Wayland où l'iGPU `amdgpu` affiche.
Le MUX n'est pas offert (`hp-wmi/gpu_mux_mode` renvoie `EINVAL`), donc tous les
connecteurs externes sont câblés sur le NVIDIA.

## Verrouiller la fréquence : le seul levier qui marche

`nvidia-smi --lock-gpu-clocks` fait exactement ce qu'il dit, et le driver
choisit la tension qui va avec. Mesuré sous charge :

| État | Fréquence | Util | Puissance |
|---|---|---:|---:|
| charge, **sans verrou** | 1 560 MHz | 100 % | **79,8 W** (contre le plafond 80 W) |
| **verrouillé ≤ 1 000 MHz** | 990 MHz | 100 % | **41,2 W** |
| après `--reset-gpu-clocks` | 1 545 MHz | 100 % | 79,3 W |

Le genou d'efficacité est autour de **1 000 MHz**. Ce n'est pas monotone : en
bas on paie du statique, en haut on paie de la tension. Le plafond de 1 800 MHz
n'est pas le facteur limitant : c'est le vBIOS à 80 W qui décide de la fréquence
réelle, autour de 1 440–1 560 MHz selon la charge. Donc pour du travail
silencieux ou thermiquement contraint, verrouiller vers 1 000 MHz est le bon
point.

C'est un **échange**, pas un gain gratuit : environ 30 % de fréquence en moins
pour environ 40 % de puissance en moins.

`--lock-memory-clocks` est accepté aussi. En revanche :

- `nvidia-smi -pl` → *« Changing power management limit is not supported for GPU »*.
  Une plage 1–100 W est annoncée, mais elle n'est pas appliquée.
- Les offsets de courbe (`GPUGraphicsClockOffset…`) existent en lecture, mais
  les écritures sont refusées : pas de Coolbits, session Wayland.
- La tension et la courbe V/F ne sont pas exposées. C'est un **underclock**,
  pas un **undervolt**.

## D3cold avec le driver chargé

La carte **peut** dormir en `D3cold` sur le boot normal, avec le driver NVIDIA
chargé et une session Plasma complète — pas besoin de VFIO ni d'un second
kernel.

```
0000:01:00.0  power_state=D3cold  runtime_status=suspended  control=auto
0000:01:00.1  runtime_status=suspended                      (fonction audio)
0000:00:01.1  power_state=D3cold  runtime_status=suspended  (le bridge, le rail)
```

Les trois descendent ensemble. Le vrai interrupteur est le bridge :
`\_SB.PCI0.GPP0` porte `_PR3 → PowerResource (PG00)`, et `PG00._OFF` coupe le
rail (`SGPC(0)` + bit EC `GFXT`). Ça ne part que quand les deux fonctions du
dGPU sont suspendues.

| Mesure | Valeur |
|---|---|
| consommation système en `D3cold` | **17,05 W** |
| consommation système, dGPU épinglé en `D0` | **24,63 W** |
| **delta** (charge CPU corrigée) | **≈ 7 W** |
| estimation de la carte en `D0` (NVML) | 10,0 W — surestimée |
| delta mesuré sur le boot `vfio-pci` | −6,7 W (cohérent) |
| premier `nvidia-smi` depuis `D3cold` | 1,75 s |
| le suivant | 0,018 s |
| retour en `D3cold` après le dernier client | 14–20 s |
| `D3cold` après login (2 boots sur 3) | 20 s |

Le gain est réel mais modeste : environ 1 h d'autonomie au repos. Ce n'est pas
la révolution.

## Ce qui empêche la carte de dormir

Le piège classique : **un descripteur ouvert ne tient pas la carte**. Pendant
qu'elle était suspendue, `kwin_wayland` et l'éditeur tenaient `/dev/nvidia0`,
`/dev/nvidiactl` et `/dev/nvidia-modeset`. Ce qui la tient, c'est un **contexte
actif**, pas un fichier ouvert.

Les quatre cas réellement observés :

1. **Un timer qui appelle `nvidia-smi` toutes les 5 minutes.** Un `nvidia-smi`
   réveille la carte. Leçon : ne jamais sonder le dGPU depuis un timer s'il est
   censé dormir. `omenctl`, lui, ne l'appelle que si le driver lié est `nvidia`,
   pas `vfio-pci`.
2. **`plasmashell` qui initialise CUDA via QtMultimedia** (le `MediaPlayer`
   d'un plasmoid). Corrigé avec `QT_FFMPEG_*_HW_DEVICE_TYPES=vaapi`.
3. **Le greeter qui laisse `power/control=on`.** Corrigé par un rechargement
   des modules après login, ou par un re-login.
4. **`kwin_wayland` qui prend un contexte G+C** (11 MiB, P5) et le garde —
   après qu'un outil tiers (`lact`) a sondé la carte, ou sur un boot sur trois
   où le compositeur possède les deux GPU. Là, seul un re-login rend la carte.

## Les layouts, et la décision

| Layout | Déterministe | Écran externe | Remarque |
|---|---|---|---|
| `igpu` (KWin n'ouvre jamais le dGPU) | **oui**, vérifié 7 h | nécessite `gpu-mode auto` + re-login | rien ne peut tenir la carte |
| `auto` (les deux GPU à KWin) | **non**, 2 boots sur 3 | marche à chaud | le cas 4 s'applique |
| boot `vfio-pci` | oui | mort (câblé sur le dGPU) | zéro daemon, −6,7 W |
| stock | oui | oui | dGPU toujours éveillé, ≈ 7 W de plus |

**Décision actuelle : retour au stock.** Le gain est réel mais modeste, et le
layout `auto` a raté un boot sur trois. `igpu` serait le choix déterministe,
mais il coûte l'écran externe, dont ce bureau a besoin. Pour une journée sur
batterie, une entrée `vfio-pci` donne les mêmes économies sans pièce mobile.

Ce qui reste utile même en stock : la vérification du binding avant d'appeler
`nvidia-smi`. Ici la carte est toujours éveillée, donc ça ne change rien, mais
c'est le bon comportement sur une machine où elle peut dormir.

## Écran externe

Un écran externe **activé** garde la carte en `D0` et coûte environ 12 W. Un
câble branché mais dont la sortie est **désactivée** dans le compositeur ne la
tient pas : mesuré avec `enabled=disabled`, `dpms=Off`, `status=connected`, la
carte est restée en `D3cold`. Donc c'est l'activation de la sortie qui réveille
la carte, pas la présence du câble.
