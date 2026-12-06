#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bot_congreso_mastodon.py

Bot Mastodon qui publie, en continu, chaque votation du Pléno du
Congreso de los Diputados (Espagne) avec le détail du vote de chaque
groupe parlementaire et le lien vers la source officielle.

Fonctionnement :
  1. Toutes les POLL_INTERVAL secondes, interroge l'API publique des
     données ouvertes du Congrès (JSON officiel, ou API de
     elcongresoentumano.es comme source alternative).
  2. Détecte les votations nouvelles (id non vu, mémorisé dans seen.json).
  3. Formate un toot de synthèse (résultat + pour/contre/abstention),
     génère un graphique des votes par groupe (PNG), puis un fil
     (thread) détaillant le vote de chaque groupe.
  4. Téléverse l'image via POST /api/v2/media et publie via
     POST /api/v1/statuses.

Installation :
  pip install requests matplotlib
  # Créer un compte Mastodon dédié, puis générer le jeton :
  #   Préférences > Développement > Nouvelle application
  #   Portées nécessaires : read:accounts, write:statuses, write:media
  #   (write:media est obligatoire pour joindre l'image au toot ;
  #    si vous modifiez les portées après coup, régénérez le jeton)

Lancement :
  export MASTODON_BASE_URL="https://mastodon.es"
  export MASTODON_TOKEN="votre_jeton_d_acces"
  python3 bot_congreso_mastodon.py

  # Ou en conteneur (plus moderne, redémarrage automatique) :
  #   Dockerfile : FROM python:3.12-slim ; pip install requests matplotlib ;
  #   COPY . /app ; CMD ["python", "bot_congreso_mastodon.py"]
  #   docker run -d --restart always \
  #     -e MASTODON_BASE_URL -e MASTODON_TOKEN \
  #     -v $PWD/seen.json:/app/seen.json bot-congreso

Personnalisation :
  DATA_SOURCE      : "congreso" (données ouvertes officielles)
                     ou "entumano" (API publique elcongresoentumano.es)
  POLL_INTERVAL    : intervalle de sondage en secondes
  POST_AS_THREAD   : True = détail par groupe en réponses au toot principal
"""

import json
import os
import sys
import time
import traceback
from typing import Any, Dict, List, Optional

import requests

import matplotlib
matplotlib.use("Agg")  # rendu sans écran, adapté à un serveur
import matplotlib.pyplot as plt

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------

MASTODON_BASE_URL = os.environ.get("MASTODON_BASE_URL", "https://mastodon.es")
MASTODON_TOKEN = os.environ.get("MASTODON_TOKEN", "va0K5DD-IZpcNledzR1rydoIQeqH0kr2qE2ey076GMk")
DATA_SOURCE = os.environ.get("DATA_SOURCE", "entumano")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "120"))
POST_AS_THREAD = os.environ.get("POST_AS_THREAD", "1") != "0"
SEEN_FILE = os.environ.get("SEEN_FILE", "seen.json")
USER_AGENT = "bot-mastodon-votes-congreso/1.0 (contact: @votre_compte)"

# Points d'accès aux données
# Données ouvertes officielles du Congrès (votations, XML/JSON) :
CONGRESO_OPENDATA = "https://www.congreso.es/es/opendata/votaciones"
# API publique en JSON, sans enregistrement (source communautaire) :
ENTUMANO_API = "https://www.elcongresoentumano.es/api/public/v1"

# Étiquettes publiées avec chaque toot
HASHTAGS = "#Congreso #Votaciones #PolíticaES"

# Tronc de caractères Mastodon (500 par défaut sur la plupart des instances)
MAX_TOOT_LEN = 480

# Ne publier que les votations à partir de cette date (format ISO).
# 29/11/2026 : élections générales, début de la nouvelle législature.
# Laisser vide pour tout publier.
SINCE_DATE = os.environ.get("SINCE_DATE", "2026-11-29")

# Image jointe : générer un graphique PNG des votes par groupe
ATTACH_IMAGE = os.environ.get("ATTACH_IMAGE", "1") != "0"
IMAGE_PATH = os.environ.get("IMAGE_PATH", "votacion.png")
ALT_TEXT = ("Gráfico de barras de los votos por grupo parlamentario: "
            "a favor, en contra, abstenciones y ausencias.")

# Couleurs du graphique (palette moderne, fond sombre)
BG = "#0f1420"
CARD = "#1a2233"
TXT = "#e8edf5"
TXT_DIM = "#8b96ab"
COLOR_SÍ = "#4ade80"
COLOR_NO = "#f87171"
COLOR_ABS = "#fbbf24"
COLOR_AUSE = "#475569"
ACCENT = "#60a5fa"


# Couleurs symboliques utilisées dans le texte des groupes
SÍ = "✅"
NO = "❌"
ABS = "⚪"
AUSE = "·"


# ----------------------------------------------------------------------------
# Récupération des votations
# ----------------------------------------------------------------------------

def fetch_json(url: str, params: Optional[Dict[str, str]] = None) -> Any:
    """Télécharge un JSON et décode-le. Lève une exception en cas d'échec."""
    resp = requests.get(
        url,
        params=params or {},
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def normalize_vote(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Normalise une votation de l'API elcongresoentumano v1 vers :
    {
      "id": str,
      "sesion": str, "fecha": str, "titulo": str,
      "resultado": str,          # "Aprobada", "Rechazada", ...
      "totales": {"sí": int, "no": int, "abstención": int},
      "grupos": [{"grupo": str, "sí": int, "no": int, "abst": int,
                  "ausentes": int}],
      "url": str                 # source de la votation
    }
    """
    try:
        tot = raw.get("totales") or {}
        resultado = ("Aprobada" if raw.get("aprobada") else "Rechazada"
                     ) if raw.get("aprobada") is not None else "n/d"
        grupos = []
        for g in raw.get("porGrupo") or []:
            grupos.append({
                "grupo": g.get("grupo") or g.get("nombre") or "?",
                "sí": int(g.get("si") or g.get("sí") or 0),
                "no": int(g.get("no") or 0),
                "abst": int(g.get("abstencion") or g.get("abst") or 0),
                "ausentes": int(g.get("ausente") or g.get("ausentes") or 0),
            })
        return {
            "id": str(raw.get("id")),
            "sesion": str(raw.get("sesion", "")),
            "fecha": str(raw.get("fecha", "")),
            "titulo": (raw.get("tituloOficial")
                       or raw.get("tituloCorto") or raw.get("titulo") or ""),
            "resultado": resultado,
            "totales": {
                "sí": int(tot.get("si") or tot.get("sí") or 0),
                "no": int(tot.get("no") or 0),
                "abstención": int(tot.get("abstencion") or 0),
            },
            "grupos": grupos,
            "url": raw.get("urlApp") or "https://elcongresoentumano.es",
        }
    except (TypeError, ValueError):
        return None


def fetch_votaciones(source: str) -> List[Dict[str, Any]]:
    """Renvoie la liste des votations, les plus récentes en premier.
    Source "entumano" : pagination sur /votaciones (20 par page max 100)."""
    if source == "entumano":
        votaciones: List[Dict[str, Any]] = []
        offset = 0
        while True:
            params = {"limit": "100", "offset": str(offset)}
            if SINCE_DATE:
                # Filtre côté serveur : seulement depuis SINCE_DATE.
                params["desde"] = SINCE_DATE
            data = fetch_json(f"{ENTUMANO_API}/votaciones", params=params)
            items = data.get("items", [])
            votaciones += items
            offset += len(items)
            if not items or offset >= int(data.get("total", 0)):
                break
        out = []
        for raw in votaciones:
            vot = normalize_vote(raw)
            if vot and vot.get("id"):
                out.append(vot)
        if SINCE_DATE:
            # Double filtre de sécurité côté client.
            out = [v for v in out if (v.get("fecha") or "") >= SINCE_DATE]
        return out
    elif source == "congreso":
        raise NotImplementedError(
            "Source 'congreso' : adaptez l'export des données ouvertes "
            f"({CONGRESO_OPENDATA}) au format attendu par normalize_vote.")
    raise ValueError(f"Source inconnue : {source}")


def enrich_with_detail(vot: Dict[str, Any]) -> Dict[str, Any]:
    """Complète une votation avec son détail /votaciones/{id}, qui fournit
    le desglose par groupe (porGrupo), absent de la liste paginée."""
    try:
        data = fetch_json(f"{ENTUMANO_API}/votaciones/{vot['id']}")
        detail = normalize_vote(data)
        if detail:
            # On conserve le titre court de la liste s'il existe déjà.
            if len(detail["titulo"]) > len(vot["titulo"]):
                pass  # le détail est plus précis, on le garde
            detail["titulo"] = detail["titulo"] or vot["titulo"]
            return detail
    except requests.RequestException as exc:
        print(f"[AVERTISSEMENT] détail indisponible pour {vot['id']} : {exc}",
              file=sys.stderr)
    return vot


# ----------------------------------------------------------------------------
# Mémorisation des votations déjà publiées
# ----------------------------------------------------------------------------

def load_seen() -> Dict[str, Any]:
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    return {"published": []}


def save_seen(seen: Dict[str, Any]) -> None:
    with open(SEEN_FILE, "w", encoding="utf-8") as fh:
        json.dump(seen, fh, ensure_ascii=False)


# ----------------------------------------------------------------------------
# Formatage des toots
# ----------------------------------------------------------------------------

def build_main_toot(vot: Dict[str, Any]) -> str:
    """Toot de synthèse : résultat global + totaux + source."""
    t = vot["totales"]
    lines = [
        "🗳️ Votación del Congreso de los Diputados",
        f"📅 {vot.get('fecha', 'fecha desconocida')} — Sesión {vot.get('sesion', '?')}",
        "",
        f"📌 {vot['titulo'][:220]}",
        "",
        f"Resultado: {vot.get('resultado', 'n/d')}",
        f"{SÍ} {t.get('sí', 0)}   {NO} {t.get('no', 0)}   "
        f"{ABS} abst. {t.get('abstención', 0)}",
        "",
        "Detalle por grupo ⬇️ (hilo)",
        f"Fuente: {vot['url']}",
        HASHTAGS,
    ]
    text = "\n".join(lines)
    return text[:MAX_TOOT_LEN]


def build_group_toot(vot: Dict[str, Any]) -> str:
    """Toot détaillé : vote de chaque groupe parlementaire."""
    rows = []
    for g in vot.get("grupos", []):
        nombre = g.get("grupo", "?")
        rows.append(
            f"{SÍ} {g.get('sí', 0)}  {NO} {g.get('no', 0)}  "
            f"{ABS} {g.get('abst', 0)}  {AUSE} abs. {g.get('ausentes', 0)}"
            f"  — {nombre}"
        )
    header = f"🧭 Detalle por grupo parlamentario — {vot.get('titulo', '')[:100]}"
    footer = f"Fuente oficial: {vot['url']}"
    body = "\n".join(rows)
    return f"{header}\n\n{body}\n\n{footer}"[:MAX_TOOT_LEN]


def split_long(text: str, limit: int = MAX_TOOT_LEN) -> List[str]:
    """Découpe un texte trop long en plusieurs toots, sur les sauts de ligne."""
    parts: List[str] = []
    current = ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            if current:
                parts.append(current)
            current = line[:limit]
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts


# ----------------------------------------------------------------------------
# Génération de l'image jointe
# ----------------------------------------------------------------------------

def build_vote_chart(vot: Dict[str, Any], path: str = IMAGE_PATH) -> str:
    """
    Génère une carte moderne au format Mastodon (1200x630 env.) :
    fond sombre, badge de résultat, barres arrondies par groupe.
    Renvoie le chemin du PNG.
    """
    from matplotlib.patches import FancyBboxPatch

    grupos = vot.get("grupos", [])
    t = vot.get("totales", {})
    aprobada = "aprob" in vot.get("resultado", "").lower()
    badge_color = COLOR_SÍ if aprobada else COLOR_NO

    n = max(len(grupos), 1)
    fig = plt.figure(figsize=(12, 6.3), dpi=100)
    fig.patch.set_facecolor(BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_facecolor(BG)
    ax.set_xlim(0, 12)
    ax.set_ylim(0, 6.3)
    ax.axis("off")

    # Carte centrale
    card = FancyBboxPatch((0.35, 0.35), 11.3, 5.6,
                          boxstyle="round,pad=0.02,rounding_size=0.25",
                          fc=CARD, ec="none", zorder=1)
    ax.add_patch(card)

    # En-tête : badge résultat + titre
    resultado = vot.get("resultado", "n/d").upper()
    ax.text(0.75, 5.55, resultado, color=badge_color, fontsize=15,
            fontweight="bold", va="center", zorder=3,
            bbox=dict(boxstyle="round,pad=0.45", fc=badge_color + "26",
                      ec=badge_color, lw=1.4))
    ax.text(0.75, 4.95, vot.get("titulo", "")[:85], color=TXT,
            fontsize=12.5, va="center", zorder=3)
    ax.text(0.75, 4.55,
            f"Congreso de los Diputados · {vot.get('fecha', '')} · "
            f"Sesión {vot.get('sesion', '?')}",
            color=TXT_DIM, fontsize=9.5, va="center", zorder=3)

    # Totaux en grosses pastilles
    pastilles = [
        (f"{t.get('sí', 0)}", COLOR_SÍ, "A FAVOR"),
        (f"{t.get('no', 0)}", COLOR_NO, "EN CONTRA"),
        (f"{t.get('abstención', 0)}", COLOR_ABS, "ABSTENCIÓN"),
    ]
    for i, (val, col, lbl) in enumerate(pastilles):
        x = 0.9 + i * 2.4
        ax.text(x, 4.0, val, color=col, fontsize=21, fontweight="bold",
                va="center", zorder=3)
        ax.text(x, 3.62, lbl, color=TXT_DIM, fontsize=8, va="center",
                zorder=3)
        ax.plot([x - 0.08, x - 0.08], [3.82, 4.18], color=col, lw=3,
                solid_capstyle="round", zorder=3)

    # Barres arrondies par groupe, avec valeurs détaillées
    bar_h = 0.26
    gap = 0.12
    y0 = 3.15
    max_total = max([sum([g.get("sí", 0), g.get("no", 0),
                          g.get("abst", 0), g.get("ausentes", 0)])
                     for g in grupos] or [1]) or 1
    scale = 7.2 / max_total
    for i, g in enumerate(grupos):
        y = y0 - i * (bar_h + gap)
        segs = [(g.get("sí", 0), COLOR_SÍ), (g.get("no", 0), COLOR_NO),
                (g.get("abst", 0), COLOR_ABS), (g.get("ausentes", 0),
                                                COLOR_AUSE)]
        ax.text(0.78, y + bar_h / 2, g.get("grupo", "?")[:34],
                color=TXT, fontsize=9, va="center", zorder=3)
        left = 4.4
        for val, col in segs:
            if val <= 0:
                continue
            width = max(val * scale, 0.05)
            ax.add_patch(FancyBboxPatch(
                (left, y), width, bar_h,
                boxstyle="round,pad=0,rounding_size=0.12",
                fc=col, ec="none", zorder=3))
            # Valeur chiffrée sur le segment (si la place le permet)
            if width > 0.35:
                ax.text(left + width / 2, y + bar_h / 2, str(val),
                        color=BG, fontsize=8, fontweight="bold",
                        va="center", ha="center", zorder=4)
            left += width
        # Détail chiffré complet à droite de la barre
        detalle = (f"{g.get('sí', 0)}✓ {g.get('no', 0)}✗ "
                   f"{g.get('abst', 0)}○ {g.get('ausentes', 0)}–")
        ax.text(left + 0.18, y + bar_h / 2, detalle,
                color=TXT_DIM, fontsize=7.5, va="center", zorder=3)

    # Récapitulatif des positions : quels groupes ont voté quoi
    a_favor = [g.get("grupo", "?") for g in grupos if g.get("sí", 0)
               >= max(g.get("no", 0), g.get("abst", 0))]
    en_contra = [g.get("grupo", "?") for g in grupos if g.get("no", 0)
                 > max(g.get("sí", 0), g.get("abst", 0))]
    y_rec = y0 - len(grupos) * (bar_h + gap) - 0.10
    if a_favor:
        ax.text(0.78, y_rec, "A favor : " + ", ".join(a_favor),
                color=COLOR_SÍ, fontsize=8.5, va="center", zorder=3)
    if en_contra:
        ax.text(0.78, y_rec - 0.28, "En contra : " + ", ".join(en_contra),
                color=COLOR_NO, fontsize=8.5, va="center", zorder=3)

    # Pied : légende + source (au-dessus du récapitulatif des positions)
    colors = [COLOR_SÍ, COLOR_NO, COLOR_ABS, COLOR_AUSE]
    x_leg = 0.78
    for lbl, col in zip(["● A favor", "● En contra", "● Abstención",
                         "● Ausentes"], colors):
        ax.text(x_leg, 0.62, lbl, color=col, fontsize=8.5,
                va="center", zorder=3)
        x_leg += 0.105 * len(lbl) + 0.32
    ax.text(11.3, 0.62, "Fuente: congreso.es", color=TXT_DIM, fontsize=8,
            va="center", ha="right", zorder=3)

    fig.savefig(path, dpi=100, facecolor=BG)
    plt.close(fig)
    return path


# ----------------------------------------------------------------------------
# Publication sur Mastodon
# ----------------------------------------------------------------------------

class MastodonClient:
    def __init__(self, base_url: str, token: str):
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
        })

    def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        resp = self.session.post(f"{self.base}{path}", json=payload, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def publish(self, text: str, in_reply_to_id: Optional[str] = None,
                visibility: str = "public",
                media_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "status": text,
            "in_reply_to_id": in_reply_to_id,
            "visibility": visibility,
        }
        if media_ids:
            payload["media_ids"] = media_ids
        return self._post("/api/v1/statuses", payload)

    def upload_media(self, image_path: str, alt_text: str,
                     ) -> Optional[str]:
        """Téléverse une image (POST /api/v2/media) et renvoie son id.
        Attend le traitement asynchrone côté serveur avant de répondre."""
        with open(image_path, "rb") as fh:
            resp = self.session.post(
                f"{self.base}/api/v2/media",
                files={"file": (os.path.basename(image_path), fh,
                                "image/png")},
                data={"description": alt_text},
                timeout=120,
            )
        if resp.status_code == 403:
            raise RuntimeError(
                "403 sur /api/v2/media : le jeton n'a probablement pas la "
                "portée write:media. Régénérez le jeton de l'application "
                "avec read:accounts, write:statuses et write:media.")
        resp.raise_for_status()
        media = resp.json()
        # L'encodage peut être asynchrone : on attend que l'URL existe.
        for _ in range(30):
            if media.get("url"):
                return media["id"]
            time.sleep(2)
            check = self.session.get(
                f"{self.base}/api/v1/media/{media['id']}", timeout=30)
            check.raise_for_status()
            media = check.json()
        return media.get("id")

    def publish_thread(self, texts: List[str], visibility: str = "public",
                       media_ids: Optional[List[str]] = None
                       ) -> Optional[str]:
        """Publie une suite de toots liés ; renvoie l'identifiant racine.
        Les médias éventuels sont joints au premier toot du fil."""
        root_id: Optional[str] = None
        reply_to: Optional[str] = None
        for index, txt in enumerate(texts):
            ids = media_ids if index == 0 else None
            res = self.publish(txt, in_reply_to_id=reply_to,
                               visibility=visibility, media_ids=ids)
            if root_id is None:
                root_id = res["id"]
            reply_to = res["id"]
        return root_id


# ----------------------------------------------------------------------------
# Boucle principale
# ----------------------------------------------------------------------------

def publish_votacion(client: MastodonClient, vot: Dict[str, Any]) -> None:
    texts = split_long(build_main_toot(vot))
    if POST_AS_THREAD:
        detail = split_long(build_group_toot(vot))
        texts += detail

    media_ids: Optional[List[str]] = None
    if ATTACH_IMAGE:
        try:
            image = build_vote_chart(vot)
            media_id = client.upload_media(image, ALT_TEXT)
            media_ids = [media_id] if media_id else None
        except Exception as exc:
            # L'image est un supplément : la publication textuelle continue.
            print(f"[AVERTISSEMENT] image non jointe : {exc}",
                  file=sys.stderr)

    client.publish_thread(texts, media_ids=media_ids)
    print(f"[OK] publié : votation {vot['id']} — {vot.get('titulo', '')[:60]}"
          f" (image : {'oui' if media_ids else 'non'})")


def run_once(client: MastodonClient, seen: Dict[str, Any]) -> int:
    """Sonde la source et publie les votations inédites. Renvoie le nombre."""
    published_ids = set(seen.get("published", []))
    new = [enrich_with_detail(v) for v in fetch_votaciones(DATA_SOURCE)
           if v["id"] not in published_ids]
    # Publier du plus ancien au plus récent pour conserver l'ordre du fil.
    for vot in reversed(new):
        try:
            publish_votacion(client, vot)
            published_ids.add(vot["id"])
        except requests.RequestException as exc:
            print(f"[ERREUR] publication {vot['id']} : {exc}", file=sys.stderr)
    seen["published"] = sorted(published_ids)[-2000:]  # éviter la croissance
    save_seen(seen)
    return len(new)


def main() -> None:
    if not MASTODON_TOKEN:
        sys.exit("Définissez MASTODON_TOKEN (jeton d'accès Mastodon).")
    client = MastodonClient(MASTODON_BASE_URL, MASTODON_TOKEN)
    seen = load_seen()
    print(f"Démarrage : source={DATA_SOURCE}, "
          f"intervalle={POLL_INTERVAL}s, instance={MASTODON_BASE_URL}")
    run_once_only = os.environ.get("RUN_ONCE", "0") == "1"
    while True:
        try:
            n = run_once(client, seen)
            if n:
                print(f"{n} nouvelle(s) votation(s) publiée(s).")
        except Exception:
            traceback.print_exc()
        if run_once_only:
            break  # mode GitHub Actions : un cycle puis arrêt
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
