#!/usr/bin/env python3
"""Pont UART <-> HTTP MULTI-doorbell (alternative à l'ESP).

À lancer sur la machine (ex. l'hôte de la VM Home Assistant) reliée aux consoles
série (root, sans mot de passe) des doorbells via des adaptateurs USB-UART — par
exemple à travers les paires libres des câbles Ethernet qui vont aux doorbells.

Home Assistant l'appelle en HTTP pour pousser le fichier ICCardDB + rebooter la
BONNE doorbell, sans que HA ait besoin d'un accès direct à l'UART.

Chaque doorbell = une entrée du dict DOORBELLS : son port série + l'URL du fichier
ICCardDB généré par HA pour ELLE. On adresse une doorbell par son `id` (paramètre
d'URL `?id=...` ou champ `"id"` du corps JSON). Avec une seule doorbell configurée,
l'`id` est optionnel.

⚠️ CÂBLAGE : mets une résistance série ~2,2 kΩ sur TX(adaptateur)->RX(doorbell) et
un GND commun, sinon le courant fantôme peut empêcher la doorbell de booter.
⚠️ NUMÉROS DE SÉRIE : chaque adaptateur doit avoir un serial UNIQUE pour un nom de
port stable (les CH340 sans serial partagent le même nom = ingérable).

Installer :  pip install pyserial
Lancer    :  python doorbell_uart_agent.py

Endpoints (jeton partagé obligatoire dans l'en-tête X-Token) :
  POST /apply?id=<nom>             -> pousse /data/ICCardDB0.ext depuis HA + reboot
  POST /send  {"id":"<nom>","cmd"} -> commande shell arbitraire sur la doorbell
  GET  /read?id=<nom>              -> dernières lignes de la console UART
  GET  /health                     -> silence_s par doorbell (surveillance HA)
  POST /relay?id=<porte>           -> impulsion temporisee sur le relais Modbus

Une console muette est reprise automatiquement (voir ECHELLE DE REPRISE) :
reouverture du port, puis reinitialisation du peripherique USB.

SÉCURITÉ : cet agent relaie des SHELLS ROOT. À n'exposer que sur un LAN de
confiance (idéalement un VLAN isolé), change le TOKEN, ne l'ouvre JAMAIS sur Internet.
"""
from __future__ import annotations

import json
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


# Journalisation TOLERANTE : stdout est redirige vers agent.log par run.cmd, et
# la console Windows est en cp1252. `errors="replace"` fait qu'un caractere
# qu'elle ne sait pas encoder devient « ? » au lieu de lever.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001
        pass            # flux sans reconfigure (pipe, test) : `log` suffit


def log(msg: str) -> None:
    """Ecrit une ligne de journal, et ne leve JAMAIS.

    Le 10/12/2026 le fil surveillant — le dernier filet de la reprise — est
    mort sur un `print`. Son `except` journalisait une exception dont le texte
    contenait U+FFFD, que la console cp1252 ne sait pas encoder : l'ecriture
    de l'erreur a tue le fil charge de reparer. **Journaliser ne doit jamais
    pouvoir casser ce qui journalise.**

    Chaque ligne est horodatee. Le 10/12/2026 l'echelle de reprise a repare
    une panne toute seule — et le journal ne permettait pas de dire QUAND,
    donc pas de savoir si la porte etait muette quand on a presente le badge.
    Un journal de panne sans heure ne sert qu'a moitie.
    """
    stamp = time.strftime("%d/%m %H:%M:%S")
    try:
        print(f"{stamp} {msg}", flush=True)
    except Exception:  # noqa: BLE001
        try:
            print(f"{stamp} " + msg.encode("ascii", "replace").decode("ascii"),
                  flush=True)
        except Exception:  # noqa: BLE001
            pass        # tant pis pour la ligne, jamais pour le fil


import serial  # pip install pyserial

# ----------------------- À ADAPTER -----------------------
BAUD = 115200
HTTP_PORT = 8765
# Deux ouvertures rapprochees ne declenchent qu'un evenement (secondes).
EVENT_MIN_INTERVAL = 3.0
# Au-dela de ce delai, on n'attribue plus l'ouverture au dernier code valide vu.
USER_WINDOW = 5.0
TOKEN = "change-me"                 # jeton partagé — à recopier côté HA

# Une entrée par doorbell. `file_url` = l'URL du fichier ICCardDB que HA génère
# POUR cette doorbell (chaque doorbell doit avoir son propre fichier côté HA).
DOORBELLS = {
    "perron": {
        "port": "/dev/ttyUSB0",     # Windows: "COM3" ; macOS: "/dev/cu.usbserial-XXXX"
        "file_url": "http://homeassistant.local:8123/local/ICCardDB0.ext",
        # (optionnel) webhook HA appele quand la doorbell OUVRE sa serrure.
        # Indispensable si la gache est pilotee par un relais : le firmware
        # n'expose PAS l'ouverture au clavier en DP Tuya, la console UART est
        # le seul endroit ou elle est visible.
        "event_url": "http://homeassistant.local:8123/api/webhook/METS_UN_ID_LONG_ET_ALEATOIRE",
    },
    # "portail": {
    #     "port": "/dev/ttyUSB1",
    #     "file_url": "http://homeassistant.local:8123/local/ICCardDB0_portail.ext",
    # },
}
# --- Relais Modbus/TCP qui commandent les gaches ------------------------------
# Optionnel. Une carte Ethernet (Waveshare Modbus POE ETH Relay) remplace le
# relais WiFi : plus de dependance au sans-fil sur le chemin d'ouverture.
#
# Le module tient LUI-MEME la temporisation (commande « flash ON ») : la gache
# se relache meme si Home Assistant, le reseau ou cet agent disparaissent
# pendant l'ouverture. C'est la raison d'etre de ce montage — personne d'autre
# que le relais ne doit decider de refermer une porte.
RELAYS: dict = {}

# --- Configuration locale, HORS du code --------------------------------------
# `doorbells.json`, a cote de ce script, ECRASE TOKEN et DOORBELLS ci-dessus :
#   {"token": "...", "doorbells": {"sous-sol": {"port": "COM4", ...}}}
# C'est ce qui permet de mettre le script a jour d'un seul wget sans perdre le
# jeton ni les ports. Sans ce fichier, les valeurs ci-dessus servent telles
# quelles, et le script reste utilisable seul.
_CONF = Path(__file__).with_name("doorbells.json")
if _CONF.exists():
    # utf-8-sig : PowerShell ecrit un BOM que json.loads refuserait.
    _conf = json.loads(_CONF.read_text(encoding="utf-8-sig"))
    TOKEN = _conf.get("token", TOKEN)
    DOORBELLS = _conf.get("doorbells", DOORBELLS)
    RELAYS = _conf.get("relays", RELAYS)
    log(f"[agent] configuration lue dans {_CONF.name}")
# ---------------------------------------------------------


# Silence attribue a une doorbell dont le port est ferme ou qui n'a jamais rien
# ecrit : une valeur enorme, jamais `None`, pour qu'elle domine toute comparaison.
NEVER_SPOKE = 99999.0

# Pause entre deux commandes d'une meme sequence (secondes).
STEP_PAUSE = 1.0

# ----------------------- ECHELLE DE REPRISE -----------------------
# Une console de doorbell parle en permanence : son silence est TOUJOURS une
# panne (voir Link.health). L'agent mesurait ce silence et le publiait sans
# jamais agir — le detecteur existait, l'actionneur manquait, et il fallait
# aller debrancher l'adaptateur a la main. Quatre fois en 2026.
#
# Le gel observe n'est pas celui que `_reader` rattrapait : `read()` ne leve
# rien, elle rend du vide indefiniment. D'ou une echelle, du plus doux au plus
# brutal, declenchee par la seule duree du silence.
SILENCE_REOPEN = 120.0      # fermer/rouvrir le port : l'equivalent logiciel du rebranchement
SILENCE_USB_RESET = 180.0   # reinitialiser le peripherique USB : le rebranchement lui-meme
RETRY_INTERVAL = 60.0       # delai minimal entre deux tentatives
# Au-dela, on renonce : un port qu'on a deja arrache trois fois ne reviendra
# pas en l'arrachant une quatrieme, et l'alerte HA (10 min) doit prendre le
# relais plutot qu'une machine qui s'acharne sur l'USB toute la nuit.
MAX_USB_RESETS = 3
# Un `reboot` envoye a la doorbell la fait taire ~1 min LEGITIMEMENT. Sans ce
# sursis, l'echelle se declencherait contre notre propre maintenance : apply ->
# reboot -> silence -> reset USB -> silence prolonge -> reset USB... en boucle,
# et le journal se remplirait de reprises a chaque Appliquer, ce qui ruinerait
# le seul signal pour lequel cette echelle existe.

SUPERVISOR_TICK = 15.0      # frequence de la ronde du surveillant

REBOOT_GRACE = 180.0


def apply_steps(file_url: str) -> list[str]:
    """Decoupe l'apply en lignes COURTES, envoyees une par une.

    Une seule longue ligne ne passe pas : quelque chose, cote doorbell, vide la
    saisie en cours a intervalles reguliers. Mesure du 19/10/2026 — la ligne de
    110 caracteres arrivait coupee, et le shell se plaignait de ses morceaux
    (`-sh: t: not found`). Allonger la pause entre octets AGGRAVE le defaut :
    a 4 ms la ligne passait, a 20 ms plus jamais. Ce n'est donc pas un debit
    trop rapide, c'est un delai de grace trop court — il faut des lignes
    breves, pas un envoi lent.

    `cd /data` d'abord : les chemins absolus coutent 6 caracteres par mot.
    """
    return [
        "cd /data",
        f"wget -O ICCardDB0.ext {file_url}",
        "rm -f ICCardDB1.ext",
        "sync",
        "reboot",
    ]


# Ce que la doorbell imprime sur sa console quand elle ouvre, et juste avant.
# Pause entre deux caracteres envoyes sur la liaison serie. Voir send_line :
# sans elle, une ligne longue arrive tronquee. 4 ms -> une seconde environ pour
# la ligne d'apply, ce qui est sans consequence.
CHAR_DELAY = 0.004

RE_UNLOCK = re.compile(r"Dev Lock on!")
RE_USER_PIN = re.compile(r"User\s+(\d+)\s+pwd is ok", re.I)
RE_CARD = re.compile(r"card.*userid:\s*(\d+)", re.I)

# Badge presente sur le lecteur, connu ou non :
#   15:32:33 idcard num 0 b4329fdd
#   15:32:33 NO card,ICCard type:0 userid:65535
# La premiere ligne donne l'UID d'un seul tenant. La seconde dit si la carte
# est enrolee : `NO card` / `userid:65535` = inconnue.
# NE PAS se rabattre sur la ligne `IdcardThread ... value <uid>` : c'est un
# debogage noyau, et le flot de la console la coupe en deux une fois sur deux
# (mesure du 01/11/2026).
RE_CARD_SEEN = re.compile(r"idcard num \d+ ([0-9a-fA-F]{6,16})")
RE_CARD_NONE = re.compile(r"NO card", re.I)
# Le firmware rend 65535 quand la carte n'est rattachee a personne : ce n'est
# PAS un numero d'utilisateur, et l'attribuer ferait mentir le journal.
UNKNOWN_USER = 65535
CARD_WINDOW = 3.0


def modbus_flash(host: str, port: int, unit: int, channel: int, tenths: int) -> None:
    """Ferme un relais pour `tenths` x 100 ms, puis il se rouvre TOUT SEUL.

    Fonction 0x05 sur le registre 0x0200+voie, la valeur portant la duree
    (max 0x7FFF). Mesure du 01/11/2026 sur un Waveshare 8 voies : voie 1
    fermee a 2 s, rouverte a 7 s pour une consigne de 5 s.

    On n'utilise PAS une simple ecriture de bobine : elle fermerait le relais
    sans rien pour le rouvrir, et une gache resterait ouverte si quoi que ce
    soit tombait entre-temps.
    """
    pdu = struct.pack(">BHH", 0x05, 0x0200 + channel, tenths)
    frame = struct.pack(">HHHB", 1, 0, len(pdu) + 1, unit) + pdu
    with socket.create_connection((host, port), timeout=3.0) as sock:
        sock.sendall(frame)
        head = sock.recv(7)
        if len(head) < 7:
            raise OSError("reponse Modbus tronquee")
        rest = sock.recv(max(0, struct.unpack(">H", head[4:6])[0] - 1))
        if rest and rest[0] & 0x80:
            raise OSError(f"exception Modbus {rest[1] if len(rest) > 1 else '?'}")


# Script PowerShell commun : retrouve le peripherique qui porte `port`, puis
# fait ce que `body` demande de son `$id`.
_PS_FIND_PORT = (
    "$d = Get-PnpDevice -Class Ports"
    " | Where-Object {{ $_.FriendlyName -like '*({port})*' }}"
    " | Select-Object -First 1;"
    "if (-not $d) {{ Write-Error 'port absent de Get-PnpDevice'; exit 2 }};"
    "$id = $d.InstanceId;"
)


def decode_console(raw: bytes) -> str:
    """Decode la sortie d'une commande Windows SANS fabriquer de U+FFFD.

    PowerShell ecrit dans l'encodage OEM de la console — cp850 sur un Windows
    francais, pas UTF-8. Le 09/12/2026 `text=True` le decodait en cp1252 et
    tuait le fil lecteur de subprocess ; `errors="replace"` a corrige ce
    plantage-la mais en a cree un autre, le 10/12 : il remplace l'octet
    indecodable par U+FFFD, que la console cp1252 ne sait pas REENCODER a
    l'ecriture. Le caractere cense sauver l'affichage le faisait planter.

    On essaie donc les encodages plausibles dans l'ordre, et `latin-1` en
    dernier parce qu'il accepte tout octet : accents lisibles, aucun U+FFFD.
    """
    for encoding in ("utf-8", "cp850", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _powershell(script: str, port: str, what: str) -> bool:
    """Execute `script`, dit pourquoi en cas d'echec, et rend le verdict.

    Droits administrateur requis : la tache planifiee doit tourner « avec les
    autorisations maximales ». Sans eux la commande refuse, et on le DIT — un
    echec silencieux ici donnerait l'illusion d'un agent qui se soigne.
    """
    if sys.platform != "win32":
        log(f"[{port}] {what} non implementee sur {sys.platform}")
        return False
    try:
        # PAS de `text=True` : PowerShell repond dans l'encodage OEM de la
        # console (cp850 sur un Windows francais), que Python decoderait en
        # cp1252 — et le fil lecteur de subprocess meurt sur un
        # `UnicodeDecodeError`. Vu en production le 09/12/2026 : l'octet 0x90
        # suffisait. On lit des octets et on decode en tolerant l'erreur.
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=60,
        )
    except Exception as err:  # noqa: BLE001
        log(f"[{port}] {what} impossible : {err}")
        return False
    if done.returncode != 0:
        raw = done.stderr or done.stdout or b""
        detail = decode_console(raw).strip().replace("\n", " ")[:200]
        log(f"[{port}] {what} refusee (code {done.returncode}) : {detail}")
        return False
    log(f"[{port}] {what} effectuee")
    return True


def usb_reset(port: str) -> bool:
    """Coupe et rend le courant au peripherique — le debranchement, en commande.

    On fait `Disable-PnpDevice` / `Enable-PnpDevice` D'ABORD, et `pnputil
    /restart-device` seulement en repli. C'est l'inverse de la premiere
    version, et c'est la lecon du 09/12/2026 : `pnputil` a rendu le code 0
    TROIS FOIS d'affilee — « peripherique USB reinitialise » dans le journal,
    port rouvert — sur un adaptateur qui est reste parfaitement mort. Un
    debranchement a la main l'a reveille en cinq secondes. Son redemarrage est
    trop leger, et comme il reussit, le repli ne s'executait jamais.
    """
    script = _PS_FIND_PORT.format(port=port) + (
        "try {"
        "  Disable-PnpDevice -InstanceId $id -Confirm:$false -ErrorAction Stop;"
        "  Start-Sleep -Seconds 2;"
        "  Enable-PnpDevice -InstanceId $id -Confirm:$false -ErrorAction Stop"
        "} catch {"
        "  pnputil /restart-device \"$id\";"
        "  if ($LASTEXITCODE -ne 0) { throw }"
        "}"
    )
    return _powershell(script, port, "reinitialisation du peripherique")


def usb_hub_reset(port: str) -> bool:
    """Reinitialise le HUB qui porte ce port — et donc TOUTES ses voies.

    Dernier recours seulement : les autres doorbells branchees sur le meme
    repartiteur perdent leur console une seconde. C'est assume, parce qu'une
    voie de hub dont les lignes de donnees lachent ne se repare pas en
    reinitialisant ce qui est au bout (vu le 08/12/2026 : alimentation
    presente, descripteurs illisibles).

    GARDE-FOU : on refuse tout parent qui ne soit pas un hub externe. Un
    peripherique branche en direct a pour parent un ROOT_HUB, et le couper
    emporterait clavier et souris avec lui.
    """
    script = _PS_FIND_PORT.format(port=port) + (
        "$parent = (Get-PnpDeviceProperty -InstanceId $id"
        " -KeyName 'DEVPKEY_Device_Parent').Data;"
        "if ($parent -notlike 'USB\\VID_*') {"
        "  Write-Error \"parent non reinitialisable: $parent\"; exit 3 };"
        "Disable-PnpDevice -InstanceId $parent -Confirm:$false -ErrorAction Stop;"
        "Start-Sleep -Seconds 3;"
        "Enable-PnpDevice -InstanceId $parent -Confirm:$false -ErrorAction Stop"
    )
    return _powershell(script, port, "reinitialisation du hub")


def relay_alive() -> bool | None:
    """Le boitier de relais repond-il ? None si aucun n'est configure."""
    if not RELAYS:
        return None
    try:
        with socket.create_connection(
            (RELAYS["host"], RELAYS.get("port", 502)), timeout=0.6
        ):
            return True
    except OSError:
        return False


class Link:
    """Une liaison série vers une doorbell (thread lecteur + buffer + envoi)."""

    def __init__(self, name: str, port: str, file_url: str, event_url: str = "") -> None:
        self.name = name
        self.port = port
        self.file_url = file_url
        self.event_url = event_url
        self._lock = threading.Lock()
        self._lines: deque[str] = deque(maxlen=400)
        self._ser: serial.Serial | None = None
        self._last_user: tuple[int, str, float] | None = None  # (id, source, instant)
        self._last_event = 0.0
        # Instant de la DERNIERE ligne recue. C'est le seul temoin qui distingue
        # une console vivante d'un adaptateur fige : le processus va bien, le
        # port est ouvert, et plus rien n'arrive. Vu deux fois en 2026.
        self._last_line_at = 0.0
        # Dernier badge presente, connu ou non : {uid, ts, known}. Sert au mode
        # apprentissage cote HA — on lit l'UID sans passer par le menu
        # d'administration de la doorbell.
        self._last_card: dict | None = None
        # --- etat de l'echelle de reprise ---
        # Instant ou l'on commence a ecouter : reference de silence tant
        # qu'aucune ligne n'est arrivee. Pose ICI, et non a la premiere
        # ouverture reussie — un port qui ne s'ouvre JAMAIS doit lui aussi
        # avoir une origine, sinon l'echelle ne sait pas le mesurer et, faute
        # de reference, se declencherait des la premiere seconde.
        self._listening_since = time.time()
        # Sursis : la doorbell redemarre, son silence est normal (REBOOT_GRACE).
        self._quiet_until = 0.0
        self._last_attempt = 0.0
        self._usb_resets = 0
        # Garde une poignee sur le fil de lecture : le surveillant doit pouvoir
        # constater sa mort et le relancer.
        self._thread: threading.Thread | None = None
        self.start_reader()

    # -- fil de lecture ------------------------------------------------------
    def start_reader(self) -> None:
        """(Re)lance la boucle de lecture. Sans effet si elle tourne deja."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._reader, daemon=True, name=f"reader-{self.name}")
        self._thread.start()

    def supervise(self) -> None:
        """Une ronde pour cette doorbell : fil vivant d'abord, echelle ensuite.

        Appelee UNIQUEMENT par le surveillant, depuis un fil qui ne lit aucun
        port. C'est tout l'interet : voir la reprise ci-dessous.
        """
        if self._thread is None or not self._thread.is_alive():
            log(f"[{self.name}] fil de lecture mort - relance")
            self.start_reader()
        self._recover_if_mute()

    def _open(self, tries: int = 0) -> serial.Serial | None:
        """Ouvre le port serie.

        `tries = 0` : indefiniment, pour le demarrage de l'agent. Sinon on rend
        None apres `tries` echecs — la reprise ne doit PAS garder le verrou
        pendant qu'un port est injoignable, sinon un `apply` en attente se
        bloquerait derriere elle au lieu d'echouer vite et de le dire.
        """
        attempt = 0
        while True:
            try:
                s = serial.Serial(self.port, BAUD, timeout=1)
                log(f"[{self.name}] port {self.port} @ {BAUD} ouvert")
                return s
            except Exception as err:  # noqa: BLE001
                attempt += 1
                if tries and attempt >= tries:
                    log(f"[{self.name}] {self.port} injoignable ({err})")
                    return None
                log(f"[{self.name}] echec ouverture {self.port}: {err} - retry 3 s")
                time.sleep(3)

    def _reader(self) -> None:
        """Enveloppe : une exception ici tuait le fil SANS un mot.

        Le 10/12/2026 le sous-sol est reste muet NEUF HEURES avec
        `usb_resets: 0`. Le journal n'avait pas une ligne : ni erreur, ni
        reprise. Un fil qui meurt sans bruit est pire qu'un fil qui plante.
        """
        try:
            self._read_loop()
        except Exception as err:  # noqa: BLE001
            log(f"[{self.name}] FIL DE LECTURE MORT ({err!r}) "
                  "- le surveillant le relancera")

    def _read_loop(self) -> None:
        # BORNEE, meme au demarrage : avec `_open()` non borne, un port
        # injoignable des le lancement faisait boucler l'ouverture a l'infini
        # DANS `_open`, la boucle ci-dessous n'etait jamais atteinte, et
        # l'echelle de reprise ne protegeait qu'un port deja ouvert une fois.
        # Or c'est au demarrage que l'adaptateur est le plus souvent fige :
        # l'agent redemarre, le peripherique est encore en erreur 31.
        self._ser = self._open(tries=1)
        buf = b""
        while True:
            if self._ser is None:
                # Port perdu : on reessaie sans tenir le verrou.
                time.sleep(3)
                with self._lock:
                    self._ser = self._open(tries=1)
                # On n'appelle PAS l'echelle ici : c'est le surveillant qui
                # s'en charge, depuis un fil que ce port ne peut pas bloquer.
                continue
            try:
                data = self._ser.read(256)
                if data:
                    buf += data
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        line = raw.decode(errors="replace").rstrip("\r")
                        self._lines.append(line)
                        self._last_line_at = time.time()
                        self._usb_resets = 0   # la console reparle : on repart a zero
                        self._watch(line)
                # Pas de `else` qui declenche l'echelle : `read` rendant du
                # vide est le cas NORMAL d'un timeout. C'est le surveillant qui
                # juge du silence, et lui seul.
            except Exception as err:  # noqa: BLE001
                # Debranchement franc : `read` leve. Ni le gel ni la mort de
                # ce fil ne passent par ici — c'est le surveillant qui les voit.
                log(f"[{self.name}] lecture: {err} - reouverture")
                time.sleep(1)
                with self._lock:
                    self._ser = self._open(tries=1)

    # -- echelle de reprise -------------------------------------------------
    def _mute_for(self) -> float:
        """Depuis combien de temps la console se tait, pour l'echelle seule.

        Reference : la derniere ligne recue, ou a defaut l'instant ou l'agent
        a commence a ecouter. On mesure le silence de LA CONSOLE, pas celui du
        port — ni une reouverture ni un echec d'ouverture ne remettent donc
        rien a zero, et c'est ce qui permet a l'echelle de monter.

        `health()` garde sa semantique propre : `silence_s` vaut None tant que
        rien n'est jamais arrive, et HA en fait NEVER_SPOKE.
        """
        return time.time() - (self._last_line_at or self._listening_since)

    def _recover_if_mute(self) -> None:
        """Rouvre le port, puis reinitialise l'USB, quand la console se tait."""
        now = time.time()
        if now < self._quiet_until:
            return                      # la doorbell redemarre : silence legitime
        mute = self._mute_for()
        if mute < SILENCE_REOPEN:
            return
        if now - self._last_attempt < RETRY_INTERVAL:
            return                      # laisser a la console le temps de reparler
        self._last_attempt = now

        if mute < SILENCE_USB_RESET:
            log(f"[{self.name}] muet depuis {mute:.0f} s - reouverture du port")
            self._reopen()
            return

        if self._usb_resets >= MAX_USB_RESETS:
            # Une seule ligne, et on se tait : inonder le journal ferait perdre
            # de vue l'alerte HA, qui est desormais le bon niveau de reponse.
            if self._usb_resets == MAX_USB_RESETS:
                self._usb_resets += 1
                log(f"[{self.name}] muet depuis {mute:.0f} s - "
                      f"{MAX_USB_RESETS} reinitialisations sans effet, abandon "
                      f"(l'alerte HA prend le relais)")
            return

        self._usb_resets += 1
        # Le DERNIER essai s'en prend au hub, pas au peripherique : une voie de
        # repartiteur dont les lignes de donnees lachent ne se repare pas en
        # reinitialisant ce qui est au bout. Les autres doorbells du meme hub
        # perdent leur console une seconde — assume, puisqu'on en est au
        # dernier recours.
        last = self._usb_resets >= MAX_USB_RESETS
        target = "hub" if last else "peripherique"
        log(f"[{self.name}] muet depuis {mute:.0f} s - reinitialisation "
              f"{target} ({self._usb_resets}/{MAX_USB_RESETS})")
        self._cycle_device(hub=last)

    def _cycle_device(self, hub: bool) -> None:
        """Lache le port, demonte le peripherique, rouvre — sous UN seul verrou.

        **On ne demande pas a Windows de demonter ce qu'on tient ouvert.** Le
        10/12/2026 `Disable-PnpDevice` a rendu « Échec générique » trois fois
        de suite — sur le peripherique puis sur le hub — pendant que l'agent
        gardait COM4 ouvert. Le descripteur est donc lache AVANT.

        Le verrou est tenu d'un bout a l'autre pour que la boucle de lecture
        ne reprenne pas le port pendant que Windows le demonte : son chemin de
        reouverture passe par le meme verrou et attend son tour.

        Et on rouvre dans TOUS les cas, reussite ou echec : un barreau qui
        echoue ne doit pas laisser la doorbell avec un port ferme.
        """
        with self._lock:
            try:
                if self._ser:
                    self._ser.close()
            except Exception:  # noqa: BLE001
                pass
            self._ser = None
            (usb_hub_reset if hub else usb_reset)(self.port)
            self._ser = self._open(tries=5)

    def _reopen(self) -> None:
        with self._lock:
            try:
                if self._ser:
                    self._ser.close()
            except Exception:  # noqa: BLE001
                pass
            self._ser = self._open(tries=5)

    # -- detection d'ouverture ---------------------------------------------
    def _watch(self, line: str) -> None:
        """Repere une ouverture sur la console et previent Home Assistant.

        Le firmware annonce `User N pwd is ok!` (ou la lecture d'un badge) PUIS
        `Dev Lock on!`. On retient donc l'identite au passage pour l'attacher a
        l'ouverture qui suit — c'est ce qui permet un journal des acces.
        """
        now = time.time()

        m = RE_CARD_SEEN.search(line)
        if m:
            self._last_card = {"uid": m.group(1).lower(), "ts": now, "known": None}
            return

        if RE_CARD_NONE.search(line):
            if self._last_card and now - self._last_card["ts"] <= CARD_WINDOW:
                self._last_card["known"] = False
            return

        m = RE_USER_PIN.search(line) or RE_CARD.search(line)
        if m:
            who = int(m.group(1))
            if who == UNKNOWN_USER:
                return
            source = "keypad" if "pwd" in line.lower() else "card"
            self._last_user = (who, source, now)
            if source == "card" and self._last_card and \
                    now - self._last_card["ts"] <= CARD_WINDOW:
                self._last_card["known"] = True
            return

        if not RE_UNLOCK.search(line):
            return

        if now - self._last_event < EVENT_MIN_INTERVAL:
            return  # le firmware peut repeter la ligne
        self._last_event = now

        user, source = None, "remote"
        if self._last_user and now - self._last_user[2] <= USER_WINDOW:
            user, source = self._last_user[0], self._last_user[1]
        self._last_user = None

        log(f"[{self.name}] OUVERTURE (source={source} user={user})")
        if self.event_url:
            threading.Thread(
                target=self._post_event,
                args=({"doorbell": self.name, "event": "unlock",
                       "user": user, "source": source, "ts": int(now)},),
                daemon=True,
            ).start()

    def _post_event(self, payload: dict) -> None:
        """Appelle le webhook HA. Jamais bloquant : la console doit continuer."""
        try:
            req = urllib.request.Request(
                self.event_url,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as err:  # noqa: BLE001
            log(f"[{self.name}] webhook injoignable: {err}")

    def send_line(self, cmd: str) -> None:
        # `reboot` fait taire la doorbell ~1 min LEGITIMEMENT. On s'accorde un
        # sursis pour que l'echelle de reprise ne se declenche pas contre notre
        # propre maintenance : apply -> reboot -> silence -> reset USB ->
        # silence prolonge -> reset USB... Pose ici et non dans /apply, pour
        # couvrir aussi un `reboot` lance a la main par /send.
        if "reboot" in cmd:
            self._quiet_until = time.time() + REBOOT_GRACE
        with self._lock:
            if self._ser is None:
                # Le dire, et non pas lever un AttributeError obscur : un apply
                # qui n'est pas parti doit se voir dans Home Assistant.
                raise OSError(f"{self.port} ferme : commande non envoyee")
            self._ser.write(b"\x15")   # Ctrl-U : efface toute saisie résiduelle
            self._ser.flush()
            time.sleep(0.25)
            # Caractere par caractere. Le shell de la doorbell PERD DES OCTETS
            # quand on lui envoie une ligne longue d'un trait pendant qu'il
            # ecrit sur sa console — et il ecrit en permanence. Mesure du
            # 19/10/2026 sur la RDC : la ligne d'apply (110 caracteres)
            # arrivait coupee en plein milieu de l'URL, suivie d'octets
            # corrompus ; rien ne s'executait, et RIEN NE LE SIGNALAIT. Le
            # sous-sol passait, lui, parce que son URL est plus courte : le
            # defaut attendait une URL assez longue pour se manifester.
            for byte in (cmd + "\n").encode():
                self._ser.write(bytes([byte]))
                self._ser.flush()
                time.sleep(CHAR_DELAY)

    def health(self) -> dict:
        """Depuis combien de temps cette doorbell n'a-t-elle rien ecrit ?

        Une console de doorbell debite en permanence (~65 Ko / 100 s). Un
        silence n'est JAMAIS un etat normal : c'est une panne. `silence_s`
        au-dela d'une minute veut dire adaptateur fige ou cable debranche —
        et dans ce cas l'agent repond encore tres bien, ce qui rend le defaut
        invisible a qui ne regarde que le processus.
        """
        now = time.time()
        card = None
        if self._last_card:
            card = {
                "uid": self._last_card["uid"],
                "age_s": round(now - self._last_card["ts"], 1),
                "known": self._last_card["known"],
            }
        return {
            "port": self.port,
            "open": self._ser is not None,
            "silence_s": round(now - self._last_line_at, 1) if self._last_line_at else None,
            "lines": len(self._lines),
            # Le dernier badge presente. DELIBEREMENT ici, et pas dans un
            # webhook : les automatisations d'ouverture ne regardent que le nom
            # de la doorbell, un evenement « badge vu » sur ce canal OUVRIRAIT
            # LA PORTE a toute carte inconnue.
            "last_card": card,
            # Etat de l'echelle de reprise, pour qu'une console rattrapee
            # toute seule laisse quand meme une trace visible.
            "quiet_grace_s": max(0.0, round(self._quiet_until - now, 1)),
            "usb_resets": self._usb_resets,
            # Un port ouvert avec un fil mort se lit `open: true` et se tait
            # pour toujours : le defaut du 10/12/2026, invisible jusque-la.
            "reader_alive": self._thread is not None and self._thread.is_alive(),
        }

    def tail(self, n: int = 60) -> list[str]:
        return list(self._lines)[-n:]


LINKS: dict[str, Link] = {
    name: Link(name, cfg["port"], cfg["file_url"], cfg.get("event_url", ""))
    for name, cfg in DOORBELLS.items()
}


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self) -> bool:
        if self.headers.get("X-Token") != TOKEN:
            self._json(403, {"error": "bad token"})
            return False
        return True

    def _link(self, name: str) -> "Link | None":
        """Résout l'id ; défaut si une seule doorbell est configurée."""
        if not name and len(LINKS) == 1:
            name = next(iter(LINKS))
        link = LINKS.get(name)
        if not link:
            self._json(404, {"error": f"doorbell inconnue: {name!r}", "known": list(LINKS)})
            return None
        return link

    def do_GET(self) -> None:  # noqa: N802
        if not self._auth():
            return
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/health":
            per = {name: link.health() for name, link in LINKS.items()}
            # Un port FERME ou qui n'a jamais rien dit compte comme un silence
            # INFINI, pas comme une absence de mesure. Sinon la pire valeur
            # ignore la doorbell morte et annonce que tout va bien — le defaut
            # exact que ce point de sante est cense rendre impossible.
            # (Mesure du 30/10/2026 : COM4 ferme, worst_silence_s = 0.3.)
            ages = [
                NEVER_SPOKE if (not h["open"] or h["silence_s"] is None)
                else h["silence_s"]
                for h in per.values()
            ]
            down = mute_doorbells(per)
            self._json(200, {
                "relay_ok": relay_alive(),
                "doorbells": per,
                "worst_silence_s": max(ages) if ages else NEVER_SPOKE,
                "down": down,
                "count": len(per),
            })
        elif parsed.path == "/read":
            link = self._link((qs.get("id") or [""])[0])
            if link:
                self._json(200, {"id": link.name, "lines": link.tail()})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._auth():
            return
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n).decode() if n else ""
        try:
            data = json.loads(raw) if raw else {}
        except Exception:  # noqa: BLE001
            data = {}
        name = (qs.get("id") or [data.get("id", "")])[0]

        if parsed.path == "/relay":
            door = (RELAYS.get("doors") or {}).get(name)
            if not door:
                self._json(404, {"error": f"porte inconnue: {name!r}",
                                 "known": list((RELAYS.get("doors") or {}))})
                return
            tenths = int(round(float(data.get("seconds", door.get("seconds", 5))) * 10))
            try:
                modbus_flash(
                    RELAYS["host"], RELAYS.get("port", 502), RELAYS.get("unit", 1),
                    int(door["channel"]), tenths,
                )
            except Exception as err:  # noqa: BLE001
                # Dire l'echec, et non pas « c'est parti » : une gache qui ne
                # s'ouvre pas doit se voir dans Home Assistant.
                log(f"[relais] {name}: {err}")
                self._json(502, {"error": str(err), "door": name})
                return
            log(f"[relais] {name}: impulsion {tenths / 10:.1f} s")
            self._json(200, {"status": "pulsed", "door": name,
                             "seconds": tenths / 10})
        elif parsed.path == "/apply":
            link = self._link(name)
            if link:
                steps = apply_steps(link.file_url)
                # Un apply qui ne part pas DOIT repondre en erreur : HA le lit
                # dans `response_variable` et te notifie. Trois echecs
                # silencieux en deux jours ont deja coute assez cher.
                try:
                    for i, step in enumerate(steps):
                        link.send_line(step)
                        if i + 1 < len(steps):
                            time.sleep(STEP_PAUSE)
                except Exception as err:  # noqa: BLE001
                    log(f"[{link.name}] apply: {err}")
                    self._json(502, {"error": str(err), "id": link.name})
                    return
                self._json(200, {"status": "apply sent", "id": link.name,
                                 "steps": len(steps)})
        elif parsed.path == "/send":
            link = self._link(name)
            if not link:
                return
            cmd = data.get("cmd", "")
            if not cmd:
                self._json(400, {"error": "missing cmd"})
                return
            try:
                link.send_line(cmd)
            except Exception as err:  # noqa: BLE001
                self._json(502, {"error": str(err), "id": link.name})
                return
            self._json(200, {"status": "sent", "id": link.name, "cmd": cmd})
        else:
            self._json(404, {"error": "not found"})

    def log_message(self, *args) -> None:  # silence
        pass


DEFAULT_TOKEN = "change-me"


def mute_doorbells(per: dict) -> list[str]:
    """Les portes MUETTES : celles qu'une alerte doit nommer.

    Un port FERME compte, bien sur. Mais un port OUVERT dont la console se
    tait compte AUSSI, et c'est ce qui manquait. Le 09/12/2026 la notification
    envoyee sur le telephone annoncait « agent injoignable » alors que l'agent
    repondait parfaitement : la doorbell en panne etait `open: True`,
    silencieuse depuis douze minutes, et n'entrait donc dans aucune liste. Le
    message ne nommait pas la porte, et on va chercher le defaut sur la
    mauvaise.
    """
    return [n for n, h in per.items()
            if not h["open"] or h["silence_s"] is None
            or h["silence_s"] > SILENCE_REOPEN]


def supervisor() -> None:
    """Ronde independante : le SEUL endroit d'ou part desormais la reprise.

    POURQUOI UN FIL A PART. Le 10/12/2026 une doorbell est restee muette NEUF
    HEURES : `open: true`, `silence_s: 32008`, `usb_resets: 0`, et pas une
    ligne au journal. L'echelle ne s'etait pas trompee — elle n'avait jamais
    tourne. Elle vivait dans la boucle de lecture, cette boucle s'est bloquee
    dans un `read()` que le pilote Windows n'a jamais rendu, et la reprise est
    partie avec elle.

    **Un mecanisme de reprise loge dans le fil qui peut se bloquer ne peut pas
    reparer un blocage.** Ce fil-ci n'ouvre aucun port et ne lit rien : il
    regarde l'heure du dernier octet de chaque doorbell, et il agit. Rien de
    ce qu'il surveille ne peut l'emporter.

    Il rattrape les deux formes du defaut : le fil MORT, qu'il relance, et le
    fil BLOQUE, dont il fait fermer le port — ce qui fait lever le `read()`
    suspendu et libere le fil.
    """
    while True:
        time.sleep(SUPERVISOR_TICK)
        for link in list(LINKS.values()):
            try:
                link.supervise()
            except Exception as err:  # noqa: BLE001
                # Le surveillant ne meurt pas : il est le dernier filet.
                log(f"[{link.name}] surveillant: {err!r}")


def main() -> None:
    if not LINKS:
        raise SystemExit("Aucune doorbell configurée (dict DOORBELLS vide).")
    if TOKEN == DEFAULT_TOKEN:
        # REFUS DE DEMARRER, et c'est voulu. Cet agent execute des commandes
        # shell ROOT sur les doorbells et ecoute sur tout le reseau : tourner
        # avec le jeton d'exemple revient a laisser les portes ouvertes a qui
        # est sur le LAN. Arrive le 19/10/2026 — une commande de migration a
        # recopie le gabarit dans doorbells.json, et PERSONNE ne l'a vu pendant
        # onze jours. Un agent qui refuse de demarrer declenche l'alerte de
        # surveillance ; un agent qui demarre mal ne declenche rien.
        raise SystemExit(
            "TOKEN non configure : il vaut encore la valeur d'exemple "
            f"'{DEFAULT_TOKEN}'. Mets un jeton propre dans doorbells.json "
            "(champ \"token\") ET dans l'en-tete X-Token cote Home Assistant."
        )
    log(f"[agent] doorbells: {', '.join(LINKS)}")
    log(f"[agent] HTTP sur 0.0.0.0:{HTTP_PORT} - endpoints /apply /send /read (param id)")
    threading.Thread(target=supervisor, daemon=True, name="supervisor").start()
    log(f"[agent] surveillant actif (ronde toutes les {SUPERVISOR_TICK:.0f} s)")
    ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
