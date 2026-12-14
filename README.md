# Quiz-Börse

Eine selbst gehostete Plattform, auf der Teams eigene Quizze erstellen, verwalten und freischalten können.

## Funktionen

- Mehrere Quizze mit eigener URL, Farbe, Mitgliedern und Rollen
- Quiz-Creator können Quizze freischalten und in der Börse listen
- Quiz- und Fachliteratur-Editoren mit Fragen, Themen, Quellen und Abschnitten
- Einladungen, Passkeys, Zwei-Faktor-Anmeldung, Lernstände und optionale Ranglisten

Dieses Repository enthält den Plattform-Code ohne vorinstallierte Quizfragen, Lehrmaterialien oder Beispielkonten.
Inhalte werden vom Betreiber über die Anwendung erstellt.

## Dateien

- `quellcode/app/quizboerse/`: Flask-Anwendung, Vorlagen und statische Dateien
- `quellcode/head.sh`, `quellcode/build.sh`: Installer und Build
- `create-quizboerse-lxc.sh`: optionaler Proxmox-LXC-Installer

## Bauen

Voraussetzungen sind Bash und Python 3. Im Ordner `quellcode` den Installer bauen:

```sh
bash build.sh
```

Das erzeugte Installationspaket ist ein Build-Ergebnis und wird nicht eingecheckt. Die Anwendung benötigt Debian- oder Ubuntu-Pakete, die der Installer bei Bedarf installiert.
