# La carte EC du 15-en1xxx

L'EC de cette machine est un ITE IT5570 (la string `ITE 5570` est dans l'image
BIOS). Il est joignable depuis l'OS avec `ec_sys` et `write_support=1`, et il
tient les ventilos, les températures, une partie de la batterie et le mode
performance.

J'ai dumpé les 256 octets, puis j'ai regardé lesquels bougent vraiment. Réponse
courte : **18 sur 256**. Le reste est du décor ou des constantes. Ce n'est pas
une carte « à 36 % » : elle est complète pour le comportement. Tout ce que l'EC
change est expliqué ; ce qui reste inconnu ne change jamais.

Je ne colle pas le dump complet ici : la fin contient un identifiant de build
de l'EC, et ça n'aide pas à comprendre la carte. Les offsets utiles sont dans
les tableaux.

## Méthode

Chaque ligne a été établie en corrélant un dump avec une source indépendante
au même instant : `hwmon`, `k10temp`, `nvidia-smi`, `ryzenadj` ou
`nbfc status -a`. Jamais en devinant.

Le fichier `ec_sys` fait 256 octets. Mon helper local s'appelle `ec_probe` ;
il n'est pas dans ce repo, mais l'équivalent tient en trois lignes :

```sh
# dump complet
sudo xxd /sys/kernel/debug/ec/ec0/io

# lire un octet
sudo dd if=/sys/kernel/debug/ec/ec0/io bs=1 skip=87 count=1 2>/dev/null | xxd

# écrire un octet : offset 0x2C, valeur 40
# à ne pas faire au hasard, voir le contrat dans safety.md
printf '\x28' | sudo dd of=/sys/kernel/debug/ec/ec0/io bs=1 seek=44 conv=notrunc
```

## Les registres vérifiés

| Offset | Type | Ce que c'est | Comment je l'ai vérifié |
|---|---|---|---|
| `0x2C` / `0x2D` | u8 | consigne ventilo CPU / GPU, en % (`XSS`) | `nbfc status -a` donne la même valeur ; `0x2E` / `0x2F` suivent |
| `0x2E` / `0x2F` | u8 | vitesse renvoyée par l'EC, en % (`XGS`) | suit `0x2C` / `0x2D` |
| `0x34` / `0x35` | u8 | consigne en krpm (`SRP`) | `255` / `255` dans tous les états : cette carte utilise la forme % |
| `0x62` | u8 | mode manuel (`OMCC`) : `0x06` = on, `0x00` = off | `0x00` sans écrivain, y compris pendant les maintiens de 12 s et 135 s |
| `0x63` | u8 | compte à rebours du mode manuel, en secondes (`XFCD`) | `0` sans écrivain ; `4` dans un ancien relevé |
| `0x57` | u8 | température CPU, °C (`CPUT`) | égale `Tctl` de `k10temp` à 1 °C près, sur une montée 72 → 85 °C |
| `0x58` | u8 | deuxième sonde CPU, °C | suit `0x57` à 1 °C |
| `0x48` | u8 | température lente, °C | monte de 48 à 52 quand `Tctl` fait 72 → 85 |
| `0x49` | u8 | température proche GPU (`TNT4`) | 57 °C quand `nvidia-smi` dit 56,9 °C |
| `0xB7` | u8 | température GPU (`GPTM`) | 55 °C vs 56,9 °C ; 56 → 61 sur une charge à 84 °C |
| `0xB0:0xB1` | u16 LE | tachymètre CPU, rpm | égal à `hwmon/fan1_input` à l'octet près, 10/10 |
| `0xB2:0xB3` | u16 LE | tachymètre GPU, rpm | égal à `hwmon/fan2_input`, 10/10 |
| `0x95` | u8 | mode perf (`HPCM`) : `0x30` Default, `0x31` Performance, `0x50` Cool | `0x30` quand `platform_profile` vaut `balanced` |
| `0x96` | u8 | niveau de charge batterie, % (`XBCH`) | `100` = `capacity` |
| `0x70:0x71` | u16 LE | capacité design batterie, mAh (`BADC`) | `6140` = 70,9 Wh à 11,55 V |
| `0x72:0x73` | u16 LE | capacité pleine, mAh (`BFCC`) | `5045` = `energy_full` 58,27 Wh / 11,55 V |
| `0x83:0x84` | u16 LE | courant batterie, mA (`MCUR`) | `0` au repos, comme `power_now` |
| `0x85:0x86` | u16 LE | charge restante, mAh (`MBRM`) | `5045` = `energy_now` / 11,55 V |
| `0x87:0x88` | u16 LE | tension batterie, mV (`MBCV`) | `12738` = 12,738 V, exact |

### Les tachymètres, sans arrondi

Trois lectures simultanées, à chaque fois le même octet :

```
fan1=1617  fan2=1201  | B0 = 51 06  B2 = B1 04  ->  0x0651 = 1617, 0x04B1 = 1201
fan1=1588  fan2=1189  | B0 = 34 06  B2 = A5 04  ->  0x0634 = 1588, 0x04A5 = 1189
fan1=1601  fan2=1218  | B0 = 41 06  B2 = C2 04  ->  0x0641 = 1601, 0x04C2 = 1218
```

### La montée en température

Seize threads sur un 8C/16T, EC et `k10temp` lus ensemble toutes les 4 s.
`0x57` est `Tctl` à un degré près :

```
Tctl  72 78 79 80 82 82 83 83 84 84 84 84 85 85
0x57  77 78 80 81 82 82 83 83 84 84 84 85 85 84
0x58  74 77 79 80 80 81 83 83 83 84 84 84 85 85
0x48  48 49 49 49 49 49 50 50 51 51 52 52 52 52
```

`0x57` est le plus rapide et le plus serré. `0x48` est plus lourd, plus amorti
— cohérent avec une sonde de carte ou de VRM, pas avec le die.

## Les 18 octets qui bougent

Six dumps : deux au repos, un en charge tous cœurs, et les trois valeurs de
`platform_profile`. Dix-huit offsets ont bougé au moins une fois :

```
0x2c 0x2d 0x2e 0x2f   consigne / retour ventilos
0x49 0x57 0x58 0x59   températures
0x62 0x63             OMCC / XFCD
0x87                  octet bas de la tension batterie
0x95                  HPCM, mode performance
0xb0 0xb1 0xb2 0xb3   tachymètres (deux mots de 16 bits)
0xb7                  GPTM, température GPU
0xba                  OCPC, profil de puissance, appartenant à l'EC
```

Les autres 238 offsets sont identiques dans les six dumps. Ce n'est pas qu'ils
sont « inconnus » : c'est qu'ils ne participent à rien de visible.

`0x59` bouge avec `0x49` (56 → 61 sur une charge à 84 °C), donc c'est une voie
de température lente, probablement côté GPU. Je ne sais pas exactement quoi.
`0xB1` et `0xB3` ne sont pas des registres à part : ce sont les octets hauts
des deux tachymètres.

## `XSS` ou `SRP` : deux façons de commander les ventilos

La même carte expose deux formes de consigne :

- **`XSS`** (`0x2C` / `0x2D`), en pourcentage. C'est ce qu'omenctl écrit.
- **`SRP`** (`0x34` / `0x35`), en krpm. C'est ce qu'OmenMon écrit par défaut.

Sur cette carte, `SRP` lit `255` / `255` aussi bien pendant qu'un écrivain
tient les ventilos qu'après qu'il les a lâchés. Autrement dit, la forme krpm
n'est pas utilisée ici. `255` est la valeur de relâchement, sur la forme que
l'écrivain possède — pas sur les deux à la fois.

### `OMCC` et `XFCD` : le mode manuel, pas le latch `XSS`

Pendant longtemps j'ai lu `0x62` / `0x63` comme un mot de 16 bits bizarre
(`0x0604`). C'est faux. Ce sont deux octets :

- `0x62` = `OMCC`, le mode manuel : `0x06` quand il est actif, `0x00` sinon.
- `0x63` = `XFCD`, le compte à rebours en secondes avant que l'EC reprenne sa
  courbe.

Le `0x0604` d'un ancien relevé, c'est donc « manuel actif, 4 secondes
restantes ». Cohérent avec le fait que le firmware oublie le mode manuel au
bout d'environ 120 s : le chemin `OMCC` / `nbfc` doit renouveler `XFCD`.

Mais le chemin `XSS` d'omenctl est différent. Avec le daemon arrêté et **une
seule** écriture de `40` dans `0x2C`, la consigne est restée à `40` pendant
**135 s**, avec `OMCC = 0x00` et `XFCD = 0` tout du long. Le ventilo est resté
autour de 2 290 rpm. Donc :

- le compte à rebours `XFCD` appartient au mode manuel `OMCC`, pas au latch
  `XSS` ;
- le latch `XSS` n'expire pas tout seul ;
- c'est pour ça qu'omenctl doit écrire `255` explicitement à la sortie.

## Résultat négatif : les limites de puissance ne sont pas dans l'EC

L'hypothèse évidente — l'EC stocke STAPM / PPT / Tctl et les réapplique — est
fausse. Test : dump, écriture de limites distinctives via `ryzenadj`
(STAPM 31 W / fast 43 W / slow 33 W), dump, diff. Puis deux dumps **sans rien
changer**, comme contrôle de dérive.

Les deux diffs sont identiques :

```
contrôle (rien changé) : 0x2E, la ligne 0x50, la ligne 0x80, la ligne 0xB0
écriture (31/43/33 W)  : 0x2E, la ligne 0x50, la ligne 0x80, la ligne 0xB0
```

Aucun octet modifié n'encode 31, 43 ou 33. Les limites vivent dans le SMU, et
nulle part côté EC. Les octets volatils sont de la télémétrie (ventilos,
températures). C'est ce qui explique aussi pourquoi un `platform_profile`
réinitialise les limites : ce n'est pas l'EC qui les garde, c'est le SMU qui
les reçoit à nouveau. Voir [`power-limits.md`](power-limits.md).

## Quels registres acceptent une écriture

Il n'y a pas de règle générale. J'ai écrit et regardé :

| Registre | Comportement |
|---|---|
| `MBDC` `0xA6` | **écrit et tenu** — et ça fait quelque chose (arrête la charge) |
| `OCPS` `0xBB` | **écrit et tenu** (≥ 10 s), mais écrire ne bouge pas `OCPC` (testé 1, 3, 7) ; effet non établi |
| `SHEN` `0xC5.7` | la valeur se relit, puis l'EC la remet en place en ~150 ms |
| `OCPC` `0xBA` | la valeur se relit, puis l'EC la remet en place en ~100 ms |
| `TAPM` `0x40` | l'écriture **n'arrive même pas** : le registre ne change jamais |

```
MBDC  0x00 -> tient
OCPS  0x00 -> tient (t = 1, 3, 6, 10 s lisent 0x00)
SHEN  0x00 -> t=0,00 s 0x00, t=0,15 s 0x80
OCPC  0x00 -> t=0,0 s 0x00, t=0,1 s 0x01
TAPM  0x00 -> 0x0b tout le temps
```

Trois comportements différents dans les mêmes 256 octets, plus le cas `H2RA`
(la région du clavier) où l'écriture se relit mais ne fait **rien du tout**.
« Est-ce que je peux écrire ce registre ? » ne se répond qu'en mesurant.

## Le latch, quand l'écrivain disparaît

C'est la mesure la plus importante pour un daemon qui possède les ventilos.
`0x2C` / `0x2D` se comportent comme un **latch**.

| Arrêt de l'écrivain | Octets de consigne | Ce que fait l'EC |
|---|---|---|
| `nbfc` propre (écrit `255`) | `255/255` | **reprend la main** : les retours bougent seuls (39→50, 21→47 %) alors que la consigne reste `255` ; ventilos 2264→2894 / 1216→2610 rpm, tenus pendant que `Tctl` redescend à 65 °C |
| `kill -9` (aucun reset) | figés à `35/16` | **tient indéfiniment** : 80 s au repos + 15 s de charge 16 threads jusqu'à `Tctl` 79 °C, consigne et retours ne bougent jamais — aucun secours de l'EC, même chaud |

Donc :

- seul un `255` explicite relâche le latch ;
- la courbe de l'EC (≈ 50 % à 65 °C) est plus raide que la courbe tunée :
  c'est plus bruyant, jamais moins sûr ;
- un daemon qui possède les ventilos doit écrire `255` sur **tous** les chemins
  de sortie, avoir un watchdog, et ne jamais compter sur l'EC pour rattraper un
  `kill -9`.

**S3 relâche aussi le latch.** Après un `rtcwake -m mem`, les consignes lisent
`255` au réveil : l'EC a repris la main pendant la suspend. Une boucle qui écrit
au changement les récupère en un tick. Tout écrivain de ventilos doit s'attendre
à ça à chaque reprise ; c'est le polling qui rend le système auto-réparant.

Voir le contrat complet dans [`safety.md`](safety.md).

## Ce qui reste sans nom

Après la correction de 2026-11-29, il reste peu de choses :

| Offset | Observation |
|---|---|
| `0x53` | `15` dans tous les échantillons ; insensible à la charge, aux ventilos, au secteur |
| `0x51`, `0x55` | stables à `0` |
| `0x40`–`0x47` | constants sous charge — **pas** des températures |
| `0x90`, `0xD4`, `0xD8` | stables dans toutes les conditions testées |

`0xBA` / `0xBB` sont peut-être `CLOW` / `CMAX` (un minimum et un maximum de
puissance), ce qui collerait mieux que `OCPC` / `OCPS` : écrire `OCPS` ne bouge
jamais `OCPC`, comme deux limites indépendantes. Mais je ne l'ai pas revérifié,
donc je garde les deux noms en tête.

## La table DMI de l'EC

`0x77`–`0x81` contient la chaîne ASCII `333-2C-2E-A`. En lisant par fenêtres de
2 octets à l'envers, on retombe sur `KBC1126`, `NPCE985` et `ITE IT5570` : des
numéros de pièce de l'EC, pas de la télémétrie. C'est pour ça que cette zone
semble « volatile » : c'est du texte statique lu à un mauvais offset.

`0x83`–`0x88` n'est pas la suite de cette table : c'est le bloc batterie
(courant, charge restante, tension). La correction de 2026-11-29 a déplacé la
frontière : la chaîne s'arrête à `0x81`.

## OmenMon et Ohman

[OmenMon](https://github.com/OmenMon/OmenMon) (GPL-3.0, Windows) est l'autre
implémentation ouverte de cet EC. Sa table vient d'une carte `08A14`. J'ai
traité ses labels comme des hypothèses et je les ai vérifiés en live sur
`88D2` :

- `0x62` / `0x63` = `OMCC` / `XFCD`, deux octets et pas un mot ;
- `0x83`–`0x88` = le bloc batterie, `0x87:0x88` = 12,738 V exactement ;
- `0xB7` = `GPTM`, une température GPU à 1–2 °C de `nvidia-smi` ;
- `0x2C` / `0x2D` en % et `0x34` / `0x35` en krpm, avec `255` comme relâchement
  sur la forme possédée.

OmenMon fait `SetLevels({255, 255})` puis `SetManual(false)` à l'arrêt et à la
suspend. C'est exactement le contrat mesuré ici, indépendamment. Ce n'est pas
une bizarrerie de cette carte, c'est le protocole.

Rien d'OmenMon n'est copié ici : ni code, ni table. Les offsets sont des faits,
revérifiés sur ma machine. Si tu réutilises les labels dans un projet GPL, cite
OmenMon directement.

[Ohman](https://github.com/P4R1H/Ohman) sonde aussi cet EC sous Linux. Sur
`88D2`, son probe annonce `ec map: OMEN 2018-2022` et `control 0x00
countdown 0 s mode 0x30`, ce qui recoupe cette carte. La valeur ajoutée ici est
la sémantique : le compte à rebours `XFCD` est le chemin `OMCC`, pas le latch
`XSS`.
