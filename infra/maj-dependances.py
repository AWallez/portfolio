#!/usr/bin/env python3
"""Mises à jour des dépendances du portfolio : déploiement du matin et relevé.

    maj-dependances.py matin              déploie ce qui est sans risque (7 h 30)
    maj-dependances.py releve             état des applis en JSON, pour le portail
    maj-dependances.py deployer web api   déploiement à la demande (bouton du portail)
    maj-dependances.py mode web manuel    passe une appli en manuel (ou en auto)

Codes de sortie : 0 succès, 1 échec, 2 mauvais usage, 3 occupé.

LA RÈGLE DU MATIN. Une appli en mode auto n'est déployée que si TOUT ce qui
l'attend est sans risque : des commits de Dependabot, qui ne touchent que les
`package.json` et `package-lock.json`, dont chaque mise à jour est corrective
ou mineure, et dont la CI était verte. Un seul commit qui ne coche pas tout,
et l'appli attend un geste : un commit écrit à la main, ou une majeure.

⚠️ `deploy.sh` tire TOUT `main`, et quel que soit le service demandé, il
applique la migration (`backend/db/`) et redémarre Caddy si son fichier a
changé (`infra/`). Un commit non sûr pas encore tiré qui touche l'un de ces
deux dossiers bloque donc le matin de TOUTES les applis. Ailleurs, il ne gêne
que la sienne : `deploy.sh api` ne reconstruit pas le site.

Python 3.11 sans dépendance, comme compose-auto-update : le NAS n'a ni pip ni
git. git passe par le conteneur `alpine/git`, comme dans `deploy.sh`.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INFRA = REPO / "infra"
ETAT = INFRA / ".maj-dependances.json"      # gitignoré : modes, cache, dernier matin
VERROU = INFRA / ".maj-dependances.lock"    # gitignoré
DEPOT = "AWallez/portfolio"
NTFY = "http://127.0.0.1:8080/"
DEPENDABOT = "49699333+dependabot[bot]@users.noreply.github.com"
REVISION = '{{index .Config.Labels "org.opencontainers.image.revision"}}'
MODES = ("auto", "manuel")
# Ce que `deploy.sh` applique quel que soit le service demandé.
COMMUNS = re.compile(r"^(infra|backend/db)/")

# Seuls fichiers qu'un commit « sans risque » peut toucher. Les workflows en font
# partie : Dependabot y met à jour les actions, et rien n'en part en production.
FICHIERS_SURS = re.compile(
    r"^(frontend|backend|admin|admin/web)/package(-lock)?\.json$"
    r"|^\.github/workflows/[^/]+\.ya?ml$")


@dataclass(frozen=True)
class App:
    id: str            # nom du service pour deploy.sh
    nom: str           # nom affiché par le portail
    conteneur: str
    chemin: str        # dossier du dépôt qui fait le service (comme check-drift.sh)
    # Les cadres montrés par le portail : (nom affiché, lockfile, paquet)
    cadres: tuple[tuple[str, str, str], ...]
    dockerfile: str | None   # d'où lire la version de Node, s'il tourne dessus


APPS = (
    App("web", "portfolio · site", "portfolio-web", "frontend",
        (("React", "frontend", "react"), ("Vite", "frontend", "vite"),
         ("Tailwind", "frontend", "tailwindcss")), None),
    App("api", "portfolio · API", "portfolio-api", "backend",
        (("Fastify", "backend", "fastify"),), "backend/Dockerfile"),
    App("admin", "portfolio · CRM", "portfolio-admin", "admin",
        (("Fastify", "admin", "fastify"), ("React", "admin/web", "react"),
         ("Vite", "admin/web", "vite")), "admin/Dockerfile"),
)
PAR_ID = {a.id: a for a in APPS}


def maintenant() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def dire(*lignes: str) -> None:
    """Le journal (`journalctl -t maj-dependances`). Sur la sortie d'erreur : la
    sortie standard du relevé ne doit porter que son JSON."""
    print(*lignes, sep="\n", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- les commits

@dataclass
class Commit:
    sha: str
    auteur: str        # adresse de l'auteur
    date: str
    titre: str
    corps: str
    fichiers: list[str] = field(default_factory=list)

    @property
    def de_dependabot(self) -> bool:
        return self.auteur == DEPENDABOT


# « Updates `vite` from 8.3.5 to 8.4.2 » (groupes), « Bumps [vite](…) from 8.3.5
# to 8.4.2. » (une seule dépendance). Une même dépendance peut revenir une fois
# par dossier : on ne la garde qu'une fois.
_PAQUET = (re.compile(r"^Updates `([^`]+)` from (\S+) to (\S+?)\.?$", re.M),
           re.compile(r"^Bumps \[([^\]]+)\]\([^)]*\) from (\S+) to (\S+?)\.?$", re.M))
_TYPE = re.compile(r"update-type: version-update:semver-(\w+)")


def paquets(texte: str) -> list[list[str]]:
    vus, liste = set(), []
    for motif in _PAQUET:
        for nom, de, a in motif.findall(texte):
            if (nom, de, a) not in vus:
                vus.add((nom, de, a))
                liste.append([nom, de, a])
    return liste


def types_annonces(corps: str) -> list[str]:
    """Les types que Dependabot écrit dans le commit : patch, minor ou major."""
    return _TYPE.findall(corps)


def ecart(de: str, a: str) -> str:
    """majeure, mineure ou corrective, d'après deux numéros de version."""
    def nombres(v: str) -> list[int]:
        return [int(x) for x in re.findall(r"\d+", v)[:3]] + [0, 0, 0]
    x, y = nombres(de), nombres(a)
    if x[0] != y[0]:
        return "majeure"
    return "mineure" if x[1] != y[1] else "corrective"


def raison_risque(c: Commit) -> str | None:
    """Pourquoi ce commit ne peut pas partir seul, ou None s'il le peut (hors CI)."""
    if not c.de_dependabot:
        return "commit écrit à la main"
    autres = [f for f in c.fichiers if not FICHIERS_SURS.match(f)]
    if autres:
        return "touche " + ", ".join(autres[:3])
    types = types_annonces(c.corps)
    if not types:
        return "type de mise à jour illisible"
    if any(t not in ("patch", "minor") for t in types):
        return "version majeure"
    return None


# ------------------------------------------------------------------- les outils

class Git:
    """git dans le conteneur `alpine/git`, comme `deploy.sh` (le NAS n'a pas git)."""

    def __init__(self, depot: Path = REPO):
        self.depot = depot

    def _lancer(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["docker", "run", "--rm", "--network", "host", "-w", "/repo",
             "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{self.depot}:/repo",
             "alpine/git", "-c", "safe.directory=/repo", *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)

    def __call__(self, *args: str) -> str:
        r = self._lancer(*args)
        if r.returncode:
            raise RuntimeError(f"git {' '.join(args[:2])} : {r.stderr.strip()[:300]}")
        return r.stdout

    def existe(self, sha: str) -> bool:
        return self._lancer("cat-file", "-e", f"{sha}^{{commit}}").returncode == 0

    def commits(self, plage: str, chemin: str | None = None) -> list[Commit]:
        args = ["log", "--format=%x1e%H%x1f%ae%x1f%cI%x1f%s%x1f%b%x1f", "--name-only", plage]
        if chemin:
            args += ["--", chemin]
        liste = []
        for bloc in self(*args).split("\x1e"):
            morceaux = bloc.split("\x1f")
            if len(morceaux) < 6:
                continue
            sha, auteur, date, titre, corps, reste = morceaux[:6]
            liste.append(Commit(sha, auteur, date, titre, corps.strip(),
                                [f for f in reste.splitlines() if f.strip()]))
        return liste


def revision(conteneur: str) -> str | None:
    """Le commit gravé dans l'image qui tourne (lu aussi par check-drift.sh)."""
    r = subprocess.run(["docker", "inspect", "-f", REVISION, conteneur],
                       capture_output=True, text=True, timeout=60)
    v = r.stdout.strip()
    return v if r.returncode == 0 and v and v != "<no value>" else None


class GitHubIndisponible(Exception):
    pass


class GitHub:
    """L'API publique, sans jeton : le dépôt est public, et 60 appels par heure
    suffisent, car tout résultat définitif est gardé dans l'état."""

    def __init__(self, depot: str = DEPOT):
        self.depot = depot

    def json(self, chemin: str):
        req = urllib.request.Request(
            f"https://api.github.com/repos/{self.depot}/{chemin}",
            headers={"Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "maj-dependances"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                raise GitHubIndisponible("limite d'appels de GitHub atteinte") from e
            raise GitHubIndisponible(f"GitHub répond {e.code}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise GitHubIndisponible("GitHub injoignable") from e

    def tete_de_la_demande(self, sha: str) -> str | None:
        """Le dernier commit de la demande de fusion d'où vient `sha` : c'est
        sur lui que la CI a tourné, pas sur le commit fusionné dans main."""
        for pr in self.json(f"commits/{sha}/pulls"):
            if pr.get("merged_at"):
                return pr["head"]["sha"]
        return None

    def verifications(self, sha: str) -> dict[str, dict]:
        """La dernière exécution de chaque vérification, par nom."""
        dernieres: dict[str, dict] = {}
        for run in self.json(f"commits/{sha}/check-runs?per_page=100")["check_runs"]:
            if run["name"] not in dernieres or run["id"] > dernieres[run["name"]]["id"]:
                dernieres[run["name"]] = run
        return dernieres

    def demandes_ouvertes(self) -> list[dict]:
        return [p for p in self.json("pulls?state=open&per_page=100")
                if p["user"]["login"] == "dependabot[bot]"]


def verifications_requises(ci: Path = REPO / ".github/workflows/ci.yml") -> list[str]:
    """Les 4 tâches de ci.yml, celles qu'exige aussi la règle du dépôt sur main.
    Lues dans le fichier pour ne jamais diverger de lui."""
    return re.findall(r"^    name: (.+)$", ci.read_text(encoding="utf-8"), re.M)


def etat_ci(runs: dict[str, dict], requises: list[str]) -> str:
    """verte, rouge ou en cours. Une tâche sautée compte comme passée, comme
    pour GitHub."""
    resultat = "verte"
    for nom in requises:
        run = runs.get(nom)
        if not run or run["status"] != "completed":
            resultat = "en cours"
        elif run["conclusion"] not in ("success", "skipped", "neutral"):
            return "rouge"
    return resultat


# --------------------------------------------------------------------- l'état

def lire_etat() -> dict:
    try:
        etat = json.loads(ETAT.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        etat = {}
    etat.setdefault("modes", {})
    etat.setdefault("ci", {})          # sha → verte | rouge (résultats définitifs)
    etat.setdefault("tetes", {})       # sha fusionné → tête de sa demande
    etat.setdefault("cadres", {})      # "app@sha" → versions des cadres
    etat.setdefault("notifies", [])    # commits déjà signalés comme en attente
    return etat


def ecrire_etat(etat: dict) -> None:
    for cle in ("ci", "tetes", "cadres"):     # caches bornés
        if len(etat[cle]) > 300:
            etat[cle] = dict(list(etat[cle].items())[-200:])
    # Fichier temporaire puis renommage : jamais d'état à moitié écrit.
    fd, tmp = tempfile.mkstemp(dir=INFRA, prefix=".maj-dependances.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(etat, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ETAT)


@contextmanager
def verrou(exclusif: bool, attente: float):
    """Exclusif pour ce qui déploie ou écrit l'état, partagé pour le relevé.
    Rend False si le verrou n'est pas venu dans le délai."""
    with open(VERROU, "a") as f:
        fin = time.monotonic() + attente
        while True:
            try:
                fcntl.flock(f, (fcntl.LOCK_EX if exclusif else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= fin:
                    yield False
                    return
                time.sleep(2)
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ------------------------------------------------------------------ l'analyse

@dataclass
class Contexte:
    git: Git
    github: GitHub
    etat: dict
    requises: list[str]
    lire_revision: object = revision
    github_erreur: str | None = None

    def ci_du_commit(self, sha: str) -> str:
        """État de la CI de la demande d'où vient le commit, ou « inconnue »."""
        if self.github_erreur:
            return "inconnue"
        try:
            tete = self.etat["tetes"].get(sha)
            if tete is None:
                tete = self.github.tete_de_la_demande(sha)
                if tete is None:
                    return "inconnue"
                self.etat["tetes"][sha] = tete
            return self.ci_de_la_tete(tete)
        except GitHubIndisponible as e:
            self.github_erreur = str(e)
            return "inconnue"

    def ci_de_la_tete(self, tete: str) -> str:
        if tete in self.etat["ci"]:
            return self.etat["ci"][tete]
        res = etat_ci(self.github.verifications(tete), self.requises)
        if res in ("verte", "rouge"):          # définitif : gardé
            self.etat["ci"][tete] = res
        return res


@dataclass
class Attente:
    commit: Commit
    raison: str | None          # None : peut partir seul
    ci: str                     # verte, rouge, en cours, inconnue, non vérifiée


@dataclass
class Plan:
    app: App
    en_service: str | None
    mode: str
    attente: list[Attente]
    raisons: list[str]          # pourquoi l'appli ne part pas seule ; vide = elle part

    @property
    def a_jour(self) -> bool:
        return self.en_service is not None and not self.attente

    @property
    def part_seule(self) -> bool:
        return bool(self.attente) and not self.raisons


def analyser(ctx: Contexte, c: Commit, avec_ci: bool) -> Attente:
    raison = raison_risque(c)
    if raison or not avec_ci:
        return Attente(c, raison, "non vérifiée")
    ci = ctx.ci_du_commit(c.sha)
    if ci != "verte":
        raison = {"rouge": "CI rouge", "en cours": "CI pas terminée"}.get(ci, "CI non vérifiable")
    return Attente(c, raison, ci)


def planifier(ctx: Contexte, avec_ci: bool) -> list[Plan]:
    tete = ctx.git("rev-parse", "HEAD").strip()
    main = ctx.git("rev-parse", "origin/main").strip()
    deja = {}   # un commit analysé une fois pour toutes les applis

    def attente(c: Commit) -> Attente:
        if c.sha not in deja:
            deja[c.sha] = analyser(ctx, c, avec_ci)
        return deja[c.sha]

    # Ce que le prochain `deploy.sh` tirera et appliquera, quel que soit le
    # service demandé.
    a_tirer = [attente(c) for c in ctx.git.commits(f"{tete}..{main}")]
    bloquants = [a for a in a_tirer
                 if a.raison and any(COMMUNS.match(f) for f in a.commit.fichiers)]

    plans = []
    for app in APPS:
        mode = ctx.etat["modes"].get(app.id, "auto")
        en_service = ctx.lire_revision(app.conteneur)
        if not en_service or not ctx.git.existe(en_service):
            plans.append(Plan(app, None, mode, [], ["version en service inconnue"]))
            continue
        liste = [attente(c) for c in ctx.git.commits(f"{en_service}..{main}", app.chemin)]
        raisons = []
        if liste:
            if mode == "manuel":
                raisons.append("mode manuel")
            raisons += sorted({f"{a.commit.sha[:7]} : {a.raison}" for a in liste if a.raison})
            autres = [a for a in bloquants if a not in liste]
            if autres:
                raisons.append(f"{autres[0].commit.sha[:7]} partirait avec ({autres[0].raison})")
        plans.append(Plan(app, en_service, mode, liste, raisons))
    return plans


def a_jour_apres(ctx: Contexte, app: App) -> bool:
    en_service = ctx.lire_revision(app.conteneur)
    return bool(en_service) and not ctx.git.commits(f"{en_service}..origin/main", app.chemin)


# -------------------------------------------------------------- les commandes

def deploy(apps: list[str]) -> int:
    """`deploy.sh` tel quel : verrou de compose-auto-update, pull, migration,
    reconstruction, retour à l'image précédente si le service n'est pas sain."""
    dire(f"→ deploy.sh {' '.join(apps)}")
    try:
        return subprocess.run([str(INFRA / "deploy.sh"), *apps], timeout=2700).returncode
    except subprocess.TimeoutExpired:
        dire("✗ deploy.sh n'a pas fini en 45 minutes")
        return 1


def resume_paquets(attentes: list[Attente], n: int = 6) -> str:
    tous = [p for a in attentes for p in paquets(a.commit.corps)]
    textes = [f"{nom} {de} → {a}" for nom, de, a in tous[:n]]
    if len(tous) > n:
        textes.append(f"et {len(tous) - n} autre(s)")
    return ", ".join(textes) or "mises à jour"


def notifier(titre: str, message: str, tags: list[str]) -> None:
    """ntfy, comme check-drift.sh : sujet et jeton lus dans infra/.env, sans le
    sourcer (il contient des `$$`)."""
    env = {}
    try:
        for ligne in (INFRA / ".env").read_text(encoding="utf-8").splitlines():
            cle, _, val = ligne.partition("=")
            env.setdefault(cle.strip(), val)
    except OSError:
        pass
    if not env.get("NTFY_TOPIC"):
        dire("✗ NTFY_TOPIC introuvable dans infra/.env : pas de notification")
        return
    corps = json.dumps({"topic": env["NTFY_TOPIC"], "title": titre,
                        "message": message, "tags": tags}).encode()
    entetes = {"Content-Type": "application/json"}
    if env.get("NTFY_TOKEN"):
        entetes["Authorization"] = f"Bearer {env['NTFY_TOKEN']}"
    try:
        urllib.request.urlopen(urllib.request.Request(NTFY, corps, entetes), timeout=20).close()
    except (urllib.error.URLError, OSError) as e:
        dire(f"✗ notification non envoyée : {e}")


def contexte() -> Contexte:
    """L'état lu ici sert au relevé quand un déploiement tient le verrou ; les
    commandes le relisent une fois le verrou pris."""
    return Contexte(Git(), GitHub(), lire_etat(), verifications_requises())


def cmd_matin(ctx: Contexte, deployer=deploy, notif=notifier) -> int:
    with verrou(True, 120) as pris:
        if not pris:
            dire("un déploiement est déjà en cours")
            return 3
        ctx.etat = lire_etat()
        ctx.git("fetch", "--quiet", "origin")
        plans = planifier(ctx, avec_ci=True)
        partants = [p for p in plans if p.part_seule]
        for p in plans:
            if p.attente and not p.part_seule:
                dire(f"{p.app.id} attend : {' ; '.join(p.raisons)}")

        bilan = {"le": maintenant(), "deployes": [], "echecs": [], "github": ctx.github_erreur}
        code = 0
        if partants:
            deployer([p.app.id for p in partants])
            for p in partants:
                entree = {"app": p.app.id, "paquets": resume_paquets(p.attente)}
                (bilan["deployes"] if a_jour_apres(ctx, p.app) else bilan["echecs"]).append(entree)
            if bilan["deployes"]:
                notif("Portfolio : correctifs en ligne",
                      "\n".join(f"{PAR_ID[d['app']].nom} : {d['paquets']}" for d in bilan["deployes"]),
                      ["package"])
            if bilan["echecs"]:
                code = 1
                notif("Portfolio : déploiement du matin en échec",
                      "\n".join(f"{PAR_ID[d['app']].nom} : {d['paquets']}" for d in bilan["echecs"])
                      + "\n\nSi le service ne redémarrait pas sain, deploy.sh a remis l'image "
                        "précédente. Détail : sudo journalctl -t maj-dependances",
                      ["warning"])

        # Une seule fois par commit : les mises à jour de Dependabot restées en
        # attente (majeure fusionnée, mode manuel, CI pas verte). Les commits
        # écrits à la main, eux, sont signalés par check-drift.sh.
        restes = [(p, a) for p in plans if p.attente and not p.part_seule
                  for a in p.attente if a.commit.de_dependabot]
        nouveaux = [(p, a) for p, a in restes if a.commit.sha not in ctx.etat["notifies"]]
        if ctx.github_erreur:   # panne passagère : on réessaie demain, sans prévenir
            nouveaux, restes = [], [(p, a) for p, a in restes if a.commit.sha in ctx.etat["notifies"]]
        if nouveaux:
            notif("Portfolio : des mises à jour t'attendent",
                  "\n".join(f"{p.app.nom} : {resume_paquets([a], 3)} ({a.raison or p.raisons[0]})"
                            for p, a in nouveaux)
                  + "\n\nÀ déployer depuis la fenêtre des mises à jour du portail.",
                  ["hourglass"])
        ctx.etat["notifies"] = sorted({a.commit.sha for _, a in restes})
        ctx.etat["matin"] = bilan
        ecrire_etat(ctx.etat)
        dire(f"matin : {len(bilan['deployes'])} déployée(s), {len(bilan['echecs'])} en échec")
        return code


def cmd_deployer(ctx: Contexte, apps: list[str], deployer=deploy) -> int:
    with verrou(True, 60) as pris:
        if not pris:
            dire("un déploiement est déjà en cours")
            return 3
        ctx.etat = lire_etat()
        code = deployer(apps)      # deploy.sh tire main : pas besoin de fetch
        echecs = [a for a in apps if not a_jour_apres(ctx, PAR_ID[a])]
        ctx.etat["derniere_action"] = {"le": maintenant(), "apps": apps, "echecs": echecs}
        ecrire_etat(ctx.etat)
        return 1 if code or echecs else 0


def cmd_mode(ctx: Contexte, app: str, mode: str) -> int:
    with verrou(True, 60) as pris:
        if not pris:
            dire("un déploiement est en cours, réessaie dans quelques minutes")
            return 3
        ctx.etat = lire_etat()
        ctx.etat["modes"][app] = mode
        ecrire_etat(ctx.etat)
        dire(f"{app} passe en {mode}")
        return 0


def cadres(ctx: Contexte, app: App, sha: str) -> list[list[str]]:
    """Les versions en service des cadres de l'appli, lues dans les lockfiles
    du commit qui tourne. Gardées dans l'état : elles ne changent qu'avec lui."""
    cle = f"{app.id}@{sha}"
    if cle in ctx.etat["cadres"]:
        return ctx.etat["cadres"][cle]
    liste, locks = [], {}
    for nom, dossier, paquet in app.cadres:
        if dossier not in locks:
            locks[dossier] = json.loads(ctx.git("show", f"{sha}:{dossier}/package-lock.json"))
        v = locks[dossier].get("packages", {}).get(f"node_modules/{paquet}", {}).get("version")
        if v:
            liste.append([nom, v])
    if app.dockerfile:
        m = re.search(r"^FROM node:(\d+)", ctx.git("show", f"{sha}:{app.dockerfile}"), re.M)
        if m:
            liste.append(["Node", m.group(1)])
    ctx.etat["cadres"][cle] = liste
    return liste


def demande(ctx: Contexte, pr: dict) -> dict:
    branche = pr["head"]["ref"]           # dependabot/<écosystème>/<dossier>/<groupe>-<hash>
    corps = pr.get("body") or ""
    liste = paquets(corps)
    if "/docker/" in branche:
        genre = "image"
    elif "/majeures-" in branche:
        genre = "majeure"
    elif "/correctifs-" in branche:
        genre = "correctifs"
    else:   # correctif de sécurité, une dépendance à la fois
        genre = "majeure" if any(ecart(de, a) == "majeure" for _, de, a in liste) else "correctifs"
    try:
        ci = "inconnue" if ctx.github_erreur else ctx.ci_de_la_tete(pr["head"]["sha"])
    except GitHubIndisponible as e:
        ctx.github_erreur, ci = str(e), "inconnue"
    return {"numero": pr["number"], "titre": pr["title"], "url": pr["html_url"],
            "ouverte_le": pr["created_at"], "genre": genre, "ci": ci,
            "fusion_auto": pr.get("auto_merge") is not None, "paquets": liste}


def apps_de_la_demande(pr: dict) -> list[str]:
    """Les applis touchées, d'après la branche ou, pour les images Docker qui
    couvrent plusieurs dossiers, d'après le texte de la demande."""
    branche = pr["head"]["ref"]
    dossiers = re.findall(r"in the /(\S+) directory", pr.get("body") or "")
    m = re.match(r"dependabot/[^/]+/(.+)/[^/]+$", branche)
    if m:
        dossiers.append(m.group(1))
    ids = []
    for app in APPS:
        if any(d == app.chemin or d.startswith(app.chemin + "/") for d in dossiers):
            ids.append(app.id)
    return ids


def section(plan: Plan, demandes: list[dict], echec_ce_matin: bool) -> str:
    """Où la fenêtre des mises à jour range l'appli, et ce que compte la carte
    du portail. Décidé ici, une seule fois, pour que les deux disent la même
    chose : « faire » attend un geste, « nuit » partira seule à 7 h 30,
    « savoir » avance sans geste, « ok » est à jour."""
    if plan.en_service is None:
        return "faire"
    if plan.attente:
        return "nuit" if plan.part_seule and not echec_ce_matin else "faire"
    # Une majeure ou une image à valider sur GitHub, ou une CI rouge.
    if any(d["genre"] != "correctifs" or d["ci"] == "rouge" for d in demandes):
        return "faire"
    # Des correctifs en route vers la fusion automatique.
    return "savoir" if demandes else "ok"


def cmd_releve(ctx: Contexte, sortie=sys.stdout) -> int:
    """Écrit l'état pour la fenêtre des mises à jour. Ne déploie rien."""
    with verrou(False, 0) as pris:
        if pris:     # sinon un déploiement tourne : on lit le dépôt tel qu'il est
            ctx.etat = lire_etat()
            try:
                ctx.git("fetch", "--quiet", "origin")
            except RuntimeError as e:
                dire(f"✗ {e}")
        try:
            ouvertes = ctx.github.demandes_ouvertes()
        except GitHubIndisponible as e:
            ctx.github_erreur, ouvertes = str(e), []
        plans = planifier(ctx, avec_ci=True)
        echecs = {e["app"] for e in (ctx.etat.get("matin") or {}).get("echecs", [])}
        apps = []
        for p in plans:
            demandes = [demande(ctx, pr) for pr in ouvertes if p.app.id in apps_de_la_demande(pr)]
            apps.append({
                "id": p.app.id, "nom": p.app.nom, "conteneur": p.app.conteneur, "mode": p.mode,
                "etat": section(p, demandes, p.app.id in echecs),
                "en_service": p.en_service[:7] if p.en_service else None,
                "cadres": cadres(ctx, p.app, p.en_service) if p.en_service else [],
                "a_jour": p.a_jour, "part_seule": p.part_seule, "raisons": p.raisons,
                "attente": [{"sha": a.commit.sha[:7], "titre": a.commit.titre, "le": a.commit.date,
                             "dependabot": a.commit.de_dependabot, "ci": a.ci,
                             "raison": a.raison, "paquets": paquets(a.commit.corps)}
                            for a in p.attente],
                "demandes": demandes,
            })
        export = {
            "version": 1, "releve_le": maintenant(), "occupe": not pris,
            "depot": f"https://github.com/{ctx.github.depot}",
            "github": ctx.github_erreur, "matin": ctx.etat.get("matin"),
            "derniere_action": ctx.etat.get("derniere_action"), "apps": apps,
            # Les actions GitHub : elles ne partent pas en production.
            "autres": [demande(ctx, pr) for pr in ouvertes if not apps_de_la_demande(pr)],
        }
        if pris:
            ecrire_etat(ctx.etat)       # garde les résultats de CI trouvés
    json.dump(export, sortie, ensure_ascii=False)
    return 0


def main(argv: list[str]) -> int:
    usage = __doc__.split("\n\n")[1]
    if not argv:
        print(usage, file=sys.stderr)
        return 2
    cmd, args = argv[0], argv[1:]
    try:
        if cmd == "matin" and not args:
            return cmd_matin(contexte())
        if cmd == "releve" and not args:
            return cmd_releve(contexte())
        if cmd == "deployer" and args and all(a in PAR_ID for a in args):
            return cmd_deployer(contexte(), list(dict.fromkeys(args)))
        if cmd == "mode" and len(args) == 2 and args[0] in PAR_ID and args[1] in MODES:
            return cmd_mode(contexte(), *args)
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
        print(f"✗ {e}", file=sys.stderr)
        if cmd == "matin":    # personne ne regarde le journal à 7 h 30
            notifier("Portfolio : le déploiement du matin n'a pas pu tourner",
                     f"{e}\n\nDétail : sudo journalctl -t maj-dependances", ["warning"])
        return 1
    print(usage, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
