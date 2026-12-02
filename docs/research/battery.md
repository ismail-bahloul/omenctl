# Batterie : ce que l'EC expose, et ce que l'OS ne voit pas

Trois choses différentes se cachent derrière « contrôle de la charge » sur
cette machine :

1. les **capacités** que l'EC publie ;
2. **`MBDC`**, un registre qui arrête la charge ;
3. **`SHEN`**, le bit derrière l'option BIOS *Adaptive Battery Extender*.

Ce ne sont pas les mêmes leviers. Le troisième est le seul qui tient un
plafond ; le deuxième arrête la charge mais ne la maintient pas ; le premier
explique pourquoi l'OS ne peut pas voir le plafond.

## Les capacités

| EC | Champ | u16 LE | Sens |
|---|---|---|---|
| `0x70` | `BADC` | 6 140 | capacité design, mAh |
| `0x72` | `BFCC` | 5 491 | capacité pleine, mAh |
| `0x74` | `BADV` | 11 550 | tension design, mV |

À 11,55 V, ça donne **70,92 Wh** de design et **63,42 Wh** de pleine après un
cycle complet — le pack est un 70,9 Wh, et l'OS ne voit que le second nombre.

Pourquoi ? Le firmware copie `BFCC` dans **les deux** champs :

```
Local5  = EC.BFCC
PBIF[1] = Local5   // DesignCapacity
PBIF[2] = Local5   // LastFullChargeCapacity
```

Donc `energy_full == energy_full_design` dans sysfs ne veut pas dire « zéro
usure ». Ça veut dire que le firmware a recopié une seule valeur dans les deux
cases. La vraie capacité design est déclarée (`BADC`) puis jamais exportée.
C'est pour ça qu'aucun outil userspace ne peut voir un plafond BIOS : il ne voit
que 100 % d'un nombre déjà plafonné.

Sur mon pack, `full / design` a valu **89,4 %** juste après un cycle complet
avec l'option BIOS désactivée, **82,6 %** avant ce cycle. La différence :
environ 6,8 points étaient le plafond ABE, environ 10,6 points sont l'usure du
pack (compteur de cycles autour de 131 à ce moment-là). Désactiver l'option a
rendu environ **+4,8 Wh**.

Au dernier relevé de ce carnet, l'option était réactivée et `BFCC` tournait
autour de **58,2 Wh**, soit 82 % du design, avec 139 cycles. La valeur bouge
avec l'état de l'option et la calibration de la jauge, pas seulement avec
l'usure.

## `SHEN` : le plafond qui tient

L'option BIOS *Adaptive Battery Extender* est exposée par le firmware sous le
nom `ABES`, et `ABES` n'est rien d'autre que :

```
Method (ABES, 0, NotSerialized) { Local0 = Zero; Local0 = EC0.SHEN; Return (Local0) }
```

`SHEN` est le bit 7 de l'octet EC **`0xC5`**. Le même octet porte `SHB1`..`SHB4`,
`SHOK`, `SHFL`, `SHNP`.

```
EC 0xC5 = 0x80   ->  SHEN = 1
\_SB.WMID.ABES -> 0x1   ("Activated")
```

Quand l'option est active, l'EC baisse `BFCC` : le pack se charge à un « Full »
plus petit, et l'OS ne peut pas faire la différence.

**C'est en lecture seule depuis Linux.** L'EC réaffirme la valeur du setup,
dans les deux sens :

```
option on    écriture 0xC5=0x00  ->  t=0,00 s 0x00    t=0,15 s 0x80 (SHEN=1)
option off   écriture 0xC5=0x80  ->  t=0,00 s 0x80    t<=0,7 s 0x00 (SHEN=0)
```

Une écriture qui se relit n'est pas une écriture qui a pris. Changer l'option
demande le setup BIOS (offset 318) ou le chemin WMI d'écriture BIOS de HP, qui
passe par le SMM.

## `MBDC` : arrêter la charge, pas tenir un niveau

HP expose deux méthodes WMI dans le DSDT :

```
Method (GBCC, 0, Serialized)      // lit
Method (SBCC, 4, Serialized)      // écrit
```

Elles opèrent sur `EC0.MBDC`, avec `MBTS` (batterie utilisable) et `ADPP`
(secteur présent) comme gardes. Ici, `MBDC` est à l'offset `0xA6` ; OmenMon
annonce `0xA5`, et comme les deux lisent `0x00`, l'écart d'un octet n'est pas
tranché. `SBCC` sait écrire deux encodages différents pour la même intention :

| | `Arg0 = 0` | `Arg0 = 0x63` |
|---|---|---|
| effacer le plafond | `MBDC &= 0xE0` | `MBDC &= 0xE0` |
| mode 1 | `MBDC = (MBDC & 0xF9) \| 0x09` | `MBDC = (MBDC & 0xFA) \| 0x0A` |
| mode 2 | `MBDC = (MBDC & 0xFA) \| 0x0A` | `MBDC = (MBDC & 0xFC) \| 0x0C` |

Après une écriture, la méthode attend le bit de complétion `MBDC & 0x10`, avec
un `Sleep(100 ms)` dans une boucle. Donc le firmware lui-même confirme que
l'écriture est arrivée.

Côté lecture, `GBCC` renvoie un enum à quatre états : `0` = aucun contrôle,
`1`, `2`, `3` (qui correspond à `MBDC & 7 == 4`). Le mode n'est reconnu que si
`MBDC` a les bits `0x18` à 1.

### Ce que le mode 2 fait vraiment

Écriture de `MBDC = 0x0A`, puis lecture une fois par seconde :

```
pas de plafond   MBDC=0x00  status=Full          (6/6)
mode 2           MBDC=0x1a  status=Discharging   (10/10)
retour           MBDC=0x00  status=Full          (6/6)
```

Le firmware le confirme aussi :

```
MBDC = 0x00   GBCC = {0x00, ...}   aucun contrôle
MBDC = 0x1a   GBCC = {0x02, ...}   mode 2
MBDC = 0x00   GBCC = {0x00, ...}   aucun contrôle
```

Mais laissé en place sur secteur, le pack **se décharge** :

```
12:05  80 %  Discharging 0x1a
12:13  70 %  Discharging 0x1a
12:20  60 %  Discharging 0x1a
12:26  55 %  Discharging 0x1a   (test arrêté là)
```

Il ne plafonne pas, et la charge ne reprend pas. Donc le mode 2, tel que testé,
c'est **« arrête de charger »**, pas « tiens à 60 % ». Un plafond à 50 % ou en
dessous ne peut pas être exclu par ce test, mais rien ne l'a montré.

Le mode 3 (`0x0C`), lui, est **inerte à 100 %** : neuf minutes avec `status=Full`
et `energy-rate` à 0 W. Il n'arrête pas la charge depuis un pack plein. La
question « est-ce qu'il plafonne une charge *commencée plus bas* ? » reste
ouverte.

### Ce qui est réversible, et ce qui ne persiste pas

- `MBDC` vit dans la RAM de l'EC. Il est effacé au cold boot.
- L'EC l'efface aussi lors d'une transition secteur : observé à `0x1a` sur
  batterie, puis `0x00` une fois le chargeur rebranché.
- Pour cette raison, rien n'est automatisé au boot. Réappliquer « arrête de
  charger » à chaque démarrage donnerait un laptop qui ne charge jamais.
- L'effacement (`MBDC = 0x00`, ou `MBDC &= 0xE0`) restaure la charge
  immédiatement.

C'est un outil manuel, pas un daemon.

## La différence avec le BIOS

Le plafond du BIOS (*Adaptive Battery Extender*) ne décharge rien : il baisse
`BFCC`, la capacité pleine rapportée. `MBDC` arrête la charge. Ce sont deux
mécanismes différents, et il ne faut pas les confondre.

## Reproduire la partie lecture seule

```sh
call() { printf '%s' "$1" > /proc/acpi/call; cat /proc/acpi/call; }
sudo sh -c "$(declare -f call); call '\\_SB.PCI0.SBRG.EC0.MBTS'"
sudo sh -c "$(declare -f call); call '\\_SB.PCI0.SBRG.EC0.MBDC'"
sudo sh -c "$(declare -f call); call '\\_SB.WMID.GBCC'"
```

Pour lire `SBCC` et comprendre le mapping des arguments, il faut désassembler
le DSDT :

```sh
cp /sys/firmware/acpi/tables/DSDT /tmp/DSDT.aml
iasl -d /tmp/DSDT.aml
grep -n 'Method (SBCC' -A 110 /tmp/DSDT.dsl
```

## Prudence

Écrire `MBDC` touche un registre EC vivant, sur la batterie. La valeur de
retour est connue (`0x00`) et testée, mais ce n'est pas un jouet. Si tu écris
ton propre outil : lis avant, écris, attends le bit `0x10`, relis `GBCC`, et
prévois toujours le chemin de retour.
