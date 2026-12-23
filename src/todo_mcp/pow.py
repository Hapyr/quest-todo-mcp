"""Rechenaufgabe vor der Anmeldung (Proof of Work) – wie ein Captcha, nur ohne fremden Dienst und ohne Rätsel.

Die Anmeldeseite bekommt eine zufällige Aufgabe und muss eine Zahl finden, mit der SHA-256(„salt.zahl“) mit einer
Reihe von Nullbits beginnt. Ein Browser braucht dafür einen Augenblick, wer massenhaft Schlüssel durchprobieren
will, zahlt denselben Preis für jeden einzelnen Versuch. Jede Aufgabe ist signiert, läuft ab und gilt einmal.

Das schützt die Formulare (Anmeldung, OAuth-Freigabe). Maschinen-Zugänge (MCP-Token, Ablage-Token, Adressbuch,
Kalender-Abo) haben lange Zufallswerte und eine eigene Bremse; dort könnte kein Client eine Aufgabe lösen.
"""

import base64
import hashlib
import hmac
import secrets
import time

TTL = 30 * 60
MAX_USED = 20_000


class Pow:
    def __init__(self, bits: int):
        self.bits = max(0, min(bits, 26))  # 0 schaltet die Aufgabe aus
        self._secret = secrets.token_bytes(32)  # neu bei jedem Start: offene Aufgaben verfallen dann
        self._used: dict[str, int] = {}

    def _sign(self, salt: str, expires: str) -> str:
        return hmac.new(self._secret, f"{salt}.{expires}.{self.bits}".encode(), hashlib.sha256).hexdigest()

    def challenge(self) -> dict[str, str]:
        salt, expires = secrets.token_hex(16), str(int(time.time()) + TTL)
        return {"pow_salt": salt, "pow_expires": expires, "pow_sig": self._sign(salt, expires)}

    def verify(self, fields) -> bool:
        """fields: Formularfelder pow_salt, pow_expires, pow_sig, pow_nonce. Eine gelöste Aufgabe gilt genau einmal."""
        if not self.bits:
            return True
        salt, expires, sig, nonce = (str(fields.get(k, "")) for k in ("pow_salt", "pow_expires", "pow_sig", "pow_nonce"))
        now = time.time()
        if (len(salt) != 32 or not expires.isdigit() or int(expires) < now or not nonce.isdigit() or len(nonce) > 12
                or not hmac.compare_digest(sig.encode(), self._sign(salt, expires).encode()) or salt in self._used):
            return False
        if not solved(salt, nonce, self.bits):
            return False
        if len(self._used) >= MAX_USED:
            self._used = {s: e for s, e in self._used.items() if e > now}
            if len(self._used) >= MAX_USED:
                return False
        self._used[salt] = int(expires)
        return True

    def solve(self, fields: dict[str, str]) -> dict[str, str]:
        """Löst eine Aufgabe – für Tests und Skripte, die sich wie ein Browser anmelden."""
        nonce = 0
        while not solved(fields["pow_salt"], str(nonce), self.bits):
            nonce += 1
        return {**fields, "pow_nonce": str(nonce)}


def solved(salt: str, nonce: str, bits: int) -> bool:
    return int.from_bytes(hashlib.sha256(f"{salt}.{nonce}".encode()).digest()[:4]) >> (32 - bits) == 0 if bits else True


# Der Löser für die Anmeldeseite. Fester Text, damit die Seite genau dieses eine Skript erlauben kann (CSP-Hash).
SCRIPT = """(() => {
  const form = document.querySelector("form[data-pow]");
  if (!form) return;
  const bits = Number(form.dataset.pow), salt = form.elements.pow_salt.value;
  const button = form.querySelector("button[type=submit]"), label = button.textContent;
  let ready = !bits;
  form.addEventListener("submit", (e) => { if (!ready && e.submitter?.value !== "deny") e.preventDefault(); });
  if (ready) return;
  button.disabled = true;
  button.textContent = "Sicherheitsprüfung …";
  // SHA-256 für einen Block (die Nachricht ist kürzer als 56 Bytes); Konstanten aus den ersten Primzahlen
  const primes = [];
  for (let n = 2; primes.length < 64; n++) if (primes.every((p) => n % p)) primes.push(n);
  const frac = (x) => ((x - Math.floor(x)) * 4294967296) >>> 0;
  const K = primes.map((p) => frac(Math.cbrt(p))), H = primes.slice(0, 8).map((p) => frac(Math.sqrt(p)));
  const w = new Uint32Array(64), rot = (x, n) => (x >>> n) | (x << (32 - n));
  const firstWord = (text) => {
    const n = text.length;
    w.fill(0, 0, 16);
    for (let i = 0; i < n; i++) w[i >> 2] |= text.charCodeAt(i) << (24 - 8 * (i & 3));
    w[n >> 2] |= 0x80 << (24 - 8 * (n & 3));
    w[15] = n * 8;
    for (let i = 16; i < 64; i++) {
      const a = w[i - 15], b = w[i - 2];
      w[i] = (w[i - 16] + (rot(a, 7) ^ rot(a, 18) ^ (a >>> 3)) + w[i - 7] + (rot(b, 17) ^ rot(b, 19) ^ (b >>> 10))) | 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let i = 0; i < 64; i++) {
      const t1 = (h + (rot(e, 6) ^ rot(e, 11) ^ rot(e, 25)) + ((e & f) ^ (~e & g)) + K[i] + w[i]) | 0;
      const t2 = ((rot(a, 2) ^ rot(a, 13) ^ rot(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
      h = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    return (H[0] + a) >>> 0;
  };
  let nonce = 0;
  const work = () => {
    for (const end = nonce + 20000; nonce < end; nonce++) {
      if (firstWord(salt + "." + nonce) >>> (32 - bits) === 0) {
        form.elements.pow_nonce.value = nonce;
        ready = true;
        button.disabled = false;
        button.textContent = label;
        return;
      }
    }
    setTimeout(work, 0);
  };
  work();
})();"""
SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
