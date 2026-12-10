"""Teste l'echelle de reprise d'une console muette.

Sans port serie, sans thread, avec une horloge pilotee : l'echelle n'est que
de la logique temporelle, et ses deux pieges ne se voient qu'en faisant
defiler le temps.

    python3 agent/test_recovery_ladder.py
"""
from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_agent():
    """Importe l'agent sans ouvrir de port ni demarrer de thread lecteur.

    On le copie a cote d'un `doorbells.json` VIDE : sans doorbell declaree, la
    construction des liens ne cree aucun thread. C'est aussi pourquoi on ne
    peut pas simplement importer le module en place.
    """
    sys.modules["serial"] = types.SimpleNamespace(
        Serial=object, SerialException=Exception
    )
    tmp = Path(tempfile.mkdtemp(prefix="doorbell-test-"))
    target = tmp / "agent_under_test.py"
    shutil.copy(HERE / "doorbell_uart_agent.py", target)
    (tmp / "doorbells.json").write_text(
        '{"token": "test-token-not-the-real-one", "doorbells": {}}',
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("agent_under_test", target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load_agent()

CLOCK = {"now": 1000.0}
agent.time = types.SimpleNamespace(
    time=lambda: CLOCK["now"], sleep=lambda s: None,
    strftime=time.strftime,          # `log` horodate : le leurre doit le fournir
)

LOG: list[str] = []
REAL_LOG = agent.log                       # avant de le remplacer par le leurre
agent.log = lambda msg: LOG.append(str(msg))

USB_RESETS: list[str] = []
HUB_RESETS: list[str] = []
REAL_USB_RESET = agent.usb_reset          # avant qu'on la remplace par le leurre
agent.usb_reset = lambda port: (USB_RESETS.append(port), True)[1]
agent.usb_hub_reset = lambda port: (HUB_RESETS.append(port), True)[1]

failures: list[str] = []


def check(case: str, expected, actual) -> None:
    ok = expected == actual
    if not ok:
        failures.append(f"{case}: attendu {expected}, obtenu {actual}")
    print(f"  {'ok   ' if ok else 'ECHEC'} {case}: {actual}")


def make_link(spoke_at: float = 1000.0):
    """Un Link sans son constructeur : on n'exerce que la DECISION.

    Les deux actions sont neutralisees et comptees — ce qu'on teste, c'est quel
    barreau l'echelle choisit et quand, pas la mecanique serie.
    """
    link = agent.Link.__new__(agent.Link)
    link.name, link.port = "sous-sol", "COM4"
    link._lock = threading.Lock()
    link._ser = None
    link._last_line_at = spoke_at
    link._listening_since = 1000.0
    link._quiet_until = 0.0
    link._last_attempt = 0.0
    link._usb_resets = 0
    link._reopens = 0
    link._reopen = lambda: setattr(link, "_reopens", link._reopens + 1)
    link._cycle_device = lambda hub: (
        (agent.usb_hub_reset if hub else agent.usb_reset)(link.port),
        setattr(link, "_reopens", link._reopens + 1))
    return link


# --- 1. Console vivante : ne toucher a rien ----------------------------------
link = make_link()
for now in (1000, 1060, 1119):
    CLOCK["now"] = now
    link._recover_if_mute()
check("console vivante -> aucune reouverture", 0, link._reopens)
check("console vivante -> aucun reset USB", 0, len(USB_RESETS))

# --- 2. Gel : reouverture a 120 s, PUIS escalade -----------------------------
USB_RESETS.clear()
link = make_link(spoke_at=1000.0)
CLOCK["now"] = 1119
link._recover_if_mute()
check("a 119 s -> rien", 0, link._reopens)

CLOCK["now"] = 1121
link._recover_if_mute()
check("a 121 s -> une reouverture", 1, link._reopens)
check("a 121 s -> pas encore de reset USB", 0, len(USB_RESETS))

# LE piege : une reouverture ne doit PAS remettre l'horloge du silence a zero,
# sinon l'echelle tourne indefiniment sur son premier barreau et n'atteint
# jamais le reset USB. C'est le defaut qu'avait la premiere version.
CLOCK["now"] = 1185
link._recover_if_mute()
check("a 185 s -> reset du peripherique (l'echelle a monte)", 1, len(USB_RESETS))
check("apres le reset USB -> le port est rouvert", 2, link._reopens)

# --- 3. L'acharnement est borne ---------------------------------------------
for step in range(1, 6):
    CLOCK["now"] = 1185 + step * 61
    link._recover_if_mute()
# Les deux premiers essais visent le peripherique, le DERNIER vise le hub :
# une voie de repartiteur morte ne se repare pas par le bout.
check("essais sur le peripherique", agent.MAX_USB_RESETS - 1, len(USB_RESETS))
check("dernier essai sur le hub", 1, len(HUB_RESETS))
check("abandon annonce une seule fois", 1, sum("abandon" in m for m in LOG))

# --- 4. La console reparle : le compteur repart de zero ----------------------
link._usb_resets = 0
link._last_line_at = CLOCK["now"]
link._last_attempt = 0.0
CLOCK["now"] += 10
link._recover_if_mute()
check("console revenue -> on la laisse tranquille",
      agent.MAX_USB_RESETS - 1, len(USB_RESETS))

# --- 5. LE SURSIS : un reboot ne doit rien declencher ------------------------
# Ce que pose send_line("reboot"). Sans lui, l'agent se battrait contre notre
# propre maintenance : apply -> reboot -> silence -> reset USB -> en boucle.
USB_RESETS.clear()
link = make_link(spoke_at=1000.0)
CLOCK["now"] = 1000.0
link._quiet_until = CLOCK["now"] + agent.REBOOT_GRACE
for now in (1121, 1170, 1179):
    CLOCK["now"] = now
    link._recover_if_mute()
check("pendant le sursis -> aucune reouverture", 0, link._reopens)
check("pendant le sursis -> aucun reset USB", 0, len(USB_RESETS))

CLOCK["now"] = 1181
link._recover_if_mute()
check("sursis expire et toujours muet -> l'echelle reprend", 1, len(USB_RESETS))

# --- 6. Boucle de lecture COINCEE : le surveillant agit quand meme ----------
# Ce cas exerçait avant l'escalade DEPUIS `_reader`. Elle n'y est plus, et
# c'est tout l'objet du correctif du 10/12/2026 : la boucle de lecture peut se
# bloquer indefiniment sur un port injoignable, le surveillant, lui, tourne.
USB_RESETS.clear()
CLOCK["now"] = 1185.0
stuck = make_link(spoke_at=1000.0)           # muet depuis 185 s
stuck._ser = None                            # le port ne s'ouvre pas
stuck._open = lambda tries=0: None
stuck._thread = types.SimpleNamespace(is_alive=lambda: True)   # fil COINCE, pas mort
stuck.start_reader = lambda: check("un fil coince ne doit PAS etre relance",
                                   "jamais", "appel")
stuck.supervise()
check("fil coince sur un port mort -> l'echelle escalade", 1, len(USB_RESETS))

# --- 7. Un port JAMAIS ouvert escalade aussi, mais pas instantanement --------
# Le trou de la premiere version : `_open()` non borne bouclait en interne au
# demarrage, la boucle de lecture n'etait jamais atteinte, et l'echelle ne
# protegeait qu'un port deja ouvert une fois. Or l'adaptateur est le plus
# souvent fige justement au demarrage de l'agent (erreur Windows 31).
USB_RESETS.clear()
never = make_link(spoke_at=0.0)          # aucune ligne n'est jamais arrivee
never._listening_since = 1000.0
CLOCK["now"] = 1001
never._recover_if_mute()
check("jamais ouvert, 1 s -> rien (pas d'acharnement au demarrage)",
      0, never._reopens)
CLOCK["now"] = 1121
never._recover_if_mute()
check("jamais ouvert, 121 s -> une reouverture", 1, never._reopens)
CLOCK["now"] = 1185
never._recover_if_mute()
check("jamais ouvert, 185 s -> reset USB", 1, len(USB_RESETS))

# --- 8. usb_reset ne doit pas mourir sur l'encodage de PowerShell ------------
# Bug de production du 09/12/2026 : `subprocess.run(..., text=True)` decodait
# en cp1252 ce que PowerShell ecrit en OEM (cp850 sur un Windows francais), et
# le fil lecteur mourait sur `UnicodeDecodeError: byte 0x90`.
real_sys, real_subprocess = agent.sys, agent.subprocess
agent.sys = types.SimpleNamespace(platform="win32")
agent.subprocess = types.SimpleNamespace(
    run=lambda *a, **kw: types.SimpleNamespace(
        returncode=1, stdout=b"", stderr=b"Echec \x90 du redemarrage"
    )
)
try:
    refused = REAL_USB_RESET("COM4")
    crashed = False
except Exception:  # noqa: BLE001
    refused, crashed = None, True
agent.sys, agent.subprocess = real_sys, real_subprocess
check("sortie PowerShell non-UTF8 -> pas d'exception", False, crashed)
check("sortie PowerShell non-UTF8 -> echec annonce", False, refused)
check("la raison est journalisee",
      True, any("refusee" in m for m in LOG))

# --- 9. LE SURVEILLANT : il relance un fil de lecture mort -------------------
# Le defaut du 10/12/2026 : fil de lecture bloque, echelle logee DEDANS, donc
# jamais executee. Neuf heures de silence avec `usb_resets: 0`.
LOG.clear()
CLOCK["now"] = 3000.0
link = make_link(spoke_at=3000.0)        # console vivante : rien a reparer
link._thread = None                      # ... mais le fil n'est plus la
restarts: list[int] = []
link.start_reader = lambda: restarts.append(1)
link.supervise()
check("fil de lecture mort -> relance", 1, len(restarts))
check("fil mort mais console vivante -> l'echelle ne bouge pas", 0, link._reopens)
check("la relance est journalisee",
      True, any("fil de lecture mort" in m for m in LOG))

# --- 10. Fil vivant mais console muette : l'echelle part quand meme ----------
CLOCK["now"] = 3150.0
link = make_link(spoke_at=3000.0)        # muet depuis 150 s
link._thread = types.SimpleNamespace(is_alive=lambda: True)
restarts = []
link.start_reader = lambda: restarts.append(1)
link.supervise()
check("fil vivant -> aucune relance", 0, len(restarts))
check("fil vivant mais console muette -> l'echelle agit", 1, link._reopens)

# --- 11. `down` nomme les portes MUETTES, pas seulement les ports fermes -----
# Le message du 09/12 disait « agent injoignable » pour une doorbell ouverte
# et silencieuse depuis douze minutes.
check("porte ouverte mais muette -> nommee",
      ["sous-sol"], agent.mute_doorbells({
          "sous-sol": {"open": True, "silence_s": 729.9},
          "rdc": {"open": True, "silence_s": 0.2}}))
check("port ferme -> nomme aussi",
      ["sous-sol"], agent.mute_doorbells({
          "sous-sol": {"open": False, "silence_s": None}}))
check("tout va bien -> personne",
      [], agent.mute_doorbells({"rdc": {"open": True, "silence_s": 0.2}}))

# --- 12. Journaliser ne doit JAMAIS lever -----------------------------------
# Le 10/12/2026 le fil surveillant est mort sur un `print` : son `except`
# ecrivait une exception contenant U+FFFD, que la console cp1252 ne sait pas
# encoder. Le dernier filet s'est dechire en ecrivant qu'il rattrapait.
class Cp1252Stdout:
    """Un flux qui refuse ce que la console Windows refuse."""

    def __init__(self) -> None:
        self.written: list[str] = []

    def write(self, text: str) -> int:
        text.encode("cp1252")              # leve sur U+FFFD, comme Windows
        self.written.append(text)
        return len(text)

    def flush(self) -> None:
        pass


real_stdout = sys.stdout
sys.stdout = hostile = Cp1252Stdout()
try:
    REAL_LOG("sous-sol: \ufffd caractere imprenable")
    REAL_LOG("une ligne ordinaire")
    raised = False
except Exception:  # noqa: BLE001
    raised = True
finally:
    sys.stdout = real_stdout
check("un caractere inencodable ne fait pas lever log()", False, raised)
check("la ligne ordinaire passe quand meme",
      True, any("ordinaire" in w for w in hostile.written))

# --- 13. Decoder la sortie console sans fabriquer de U+FFFD -----------------
# C'est U+FFFD qui a tue le surveillant : `errors="replace"` le FABRIQUAIT a
# la lecture, et la console cp1252 ne sait pas le reecrire.
cp850 = "Le peripherique n'est pas connecte".encode("cp850")
accented = "Acces refuse".encode("cp850")
for label, raw in (("cp850 ordinaire", cp850), ("accents", accented),
                   ("octets arbitraires", bytes(range(256)))):
    decoded = agent.decode_console(raw)
    check(f"decode_console, {label} -> aucun U+FFFD",
          False, "\ufffd" in decoded)
check("decode_console rend bien du texte",
      True, "connecte" in agent.decode_console(cp850))

# --- 14. Le port est LACHE avant qu'on demonte le peripherique --------------
# Le 10/12/2026 `Disable-PnpDevice` a rendu « Echec generique » trois fois de
# suite pendant que l'agent tenait COM4 ouvert. On ne demande pas a Windows de
# demonter ce qu'on tient.
order: list[str] = []


class FakeSerial:
    def close(self) -> None:
        order.append("close")


cyc = make_link(spoke_at=1000.0)
cyc._ser = FakeSerial()
cyc._open = lambda tries=0: "port-rouvert"
saved = agent.usb_reset
agent.usb_reset = lambda port: (order.append("reset"), True)[1]
agent.Link._cycle_device(cyc, hub=False)          # la VRAIE methode
agent.usb_reset = saved
check("le port est lache AVANT la reinitialisation", ["close", "reset"], order)
check("et rouvert apres", "port-rouvert", cyc._ser)

# Meme en cas d'echec, on ne laisse pas la doorbell port ferme.
cyc2 = make_link(spoke_at=1000.0)
cyc2._ser = FakeSerial()
cyc2._open = lambda tries=0: "port-rouvert"
saved = agent.usb_reset
agent.usb_reset = lambda port: False              # le barreau echoue
agent.Link._cycle_device(cyc2, hub=False)
agent.usb_reset = saved
check("barreau en echec -> le port est rouvert quand meme",
      "port-rouvert", cyc2._ser)

print()
if failures:
    print("ECHECS :")
    for failure in failures:
        print("  -", failure)
    sys.exit(1)
print("tout passe")
