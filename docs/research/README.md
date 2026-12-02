# La recherche derrière omenctl

C'est mon carnet de labo, pas une doc HP. Tout ce qui est écrit ici a été
mesuré sur une seule machine, avec `ec_sys`, `ryzen_smu`, `nvidia-smi` et
quelques scripts. Quand je ne sais pas, je le dis. Quand un test a donné un
résultat négatif, je le garde : ça évite de le refaire.

La machine :

| | |
|---|---|
| Modèle | HP OMEN Laptop 15-en1xxx |
| CPU | Ryzen 7 5800H (Cezanne), 8 cœurs / 16 threads |
| dGPU | RTX 3070 Mobile, 80 W |
| Carte (DMI) | `88D2` |
| BIOS | AMI F.30 |
| OS | CachyOS, kernel 7.3, Wayland / KDE |

Le contrôle des ventilos n'est validé que sur `88D2`. Le reste (limites CPU,
batterie, dGPU) est plus portable, mais les offsets EC, eux, ne le sont pas.
Recopier une table comme celle-ci sur une autre OMEN sans mesurer, c'est le
meilleur moyen de figer les ventilos.

## Pourquoi c'est dans le même repo que le code

Parce que les constantes de [`omenctl.py`](../../omenctl.py) doivent avoir une
source. Si le code dit `0x2C` et `255`, il faut pouvoir cliquer et voir pourquoi.
Les pages ci-dessous sont cette source.

## Les pages

| Page | Ce qu'il y a dedans |
|---|---|
| [`ec-map.md`](ec-map.md) | La carte EC : les 18 octets qui bougent, `XSS` / `SRP`, `OMCC` / `XFCD`, les tachymètres, et le latch des ventilos |
| [`power-limits.md`](power-limits.md) | Les limites SMU, `ryzenadj`, le watcher anti-drift, et pourquoi l'undervolt est fermé |
| [`dgpu.md`](dgpu.md) | Verrouillage de fréquence, D3cold / RTD3, les chiffres et les pièges |
| [`battery.md`](battery.md) | La charge, `MBDC`, `SHEN` / Adaptive Battery Extender, et la capacité que l'OS ne voit pas |
| [`safety.md`](safety.md) | Le contrat de sécurité d'omenctl : `255`, watchdog, fail-safe, et les mesures derrière |
| [`capabilities.md`](capabilities.md) | La version courte : ce que cette machine sait faire, et ce qu'elle refuse |

## Comment j'ai mesuré

Trois règles, apprises à mes dépens :

1. **Jamais une valeur toute seule.** Chaque octet EC est corrélé au même
   instant avec une source indépendante : `hwmon`, `k10temp`, `nvidia-smi`,
   `ryzenadj` ou la config de `nbfc`.
2. **Une écriture qui se relit n'est pas une écriture qui a pris.** Certains
   registres acceptent la valeur, la renvoient, puis l'EC la remet en place
   100 ms plus tard. D'autres la gardent et ne font rien. Il faut regarder
   l'effet, pas l'écho.
3. **Un test négatif vaut un test positif.** « Ça ne bouge pas » est une
   information. C'est ce qui permet de dire que les limites de puissance ne
   sont pas dans l'EC, ou que le RGB du clavier n'est pas pilotable.

## Reproduire le minimum

```sh
# ce que la carte expose, sans rien écrire
sudo omenctl probe

# les limites SMU en cours, tels que ryzenadj les voit
ryzenadj --info

# l'EC brut (attention : écriture possible)
sudo modprobe ec_sys write_support=1
sudo xxd /sys/kernel/debug/ec/ec0/io

# la batterie, en lecture seule
cat /sys/class/power_supply/BAT0/energy_full
cat /sys/class/power_supply/BAT0/energy_full_design
```

`ec_sys` avec `write_support=1` ouvre un accès direct à l'EC. Sur cette
machine, une écriture au mauvais endroit peut figer les ventilos. Le contrat
pour les rendre à l'EC est dans [`safety.md`](safety.md).

## Crédits

[OmenMon](https://github.com/OmenMon/OmenMon) (GPL-3.0, Windows) est l'autre
implémentation ouverte de cet EC. Ses labels DSDT viennent d'une carte
`08A14` ; je les ai traités comme des hypothèses et revérifiés en live sur
`88D2`. Les faits sont ici, le code et la table ne sont pas copiés. Si tu
réutilises les labels dans un projet GPL, cite OmenMon directement.

[Ohman](https://github.com/P4R1H/Ohman) sonde aussi cet EC sous Linux. Nos
mesures se recoupent sur `OMCC` / `XFCD` et sur la carte ; la différence est
dans le détail du latch `XSS`, documenté ici.
