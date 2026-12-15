"""Tests de maj-dependances.py, sans git, Docker ni GitHub : une histoire de
dépôt linéaire simulée, comme celle de main (fusions en squash).

    python3 -m unittest discover -s infra -p "test_*.py"
"""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "maj_dependances", Path(__file__).with_name("maj-dependances.py"))
md = importlib.util.module_from_spec(_SPEC)
sys.modules["maj_dependances"] = md      # les dataclasses le cherchent là
_SPEC.loader.exec_module(md)

REQUISES = ["Frontend — lint, build & tests", "Backend — typecheck, tests & audit",
            "Admin (CRM) — typecheck, tests & audit", "Infra — compose, scripts, Caddyfile & images"]


def corps_dependabot(*maj, type_="patch"):
    """Le corps d'un commit fusionné par Dependabot. `maj` : (paquet, de, à)."""
    lignes = [f"Updates `{n}` from {de} to {a}" for n, de, a in maj]
    bloc = "\n".join(f"- dependency-name: {n}\n  dependency-version: {a}\n"
                     f"  dependency-type: direct:production\n"
                     f"  update-type: version-update:semver-{type_}" for n, _, a in maj)
    return "\n\n".join(lignes) + "\n\n---\nupdated-dependencies:\n" + bloc + "\n...\n"


def bot(sha, fichiers, *maj, type_="patch"):
    return md.Commit(sha, md.DEPENDABOT, "2026-12-15T07:00:00+01:00",
                     f"chore(deps): bump {sha}", corps_dependabot(*maj, type_=type_), fichiers)


def humain(sha, fichiers):
    return md.Commit(sha, "alex@example.org", "2026-12-15T07:00:00+01:00",
                     f"fix: {sha}", "", fichiers)


class FauxGit:
    """Histoire linéaire : `base`, puis les commits dans l'ordre."""

    def __init__(self, commits, tete="base"):
        self.ordre = ["base"] + [c.sha for c in commits]
        self.par_sha = {c.sha: c for c in commits}
        self.tete = tete
        self.fichiers = {}       # (sha, chemin) → contenu
        self.appels = []

    def _pos(self, ref):
        return len(self.ordre) - 1 if ref == "origin/main" else self.ordre.index(ref)

    def __call__(self, *args):
        self.appels.append(args)
        if args[0] == "rev-parse":
            return (self.tete if args[1] == "HEAD" else self.ordre[-1]) + "\n"
        if args[0] == "fetch":
            return ""
        if args[0] == "show":
            sha, chemin = args[1].split(":", 1)
            vide = '{"packages": {}}' if chemin.endswith(".json") else ""
            return self.fichiers.get((sha, chemin), vide)
        raise AssertionError(args)

    def existe(self, sha):
        return sha in self.ordre

    def commits(self, plage, chemin=None):
        a, b = plage.split("..")
        liste = [self.par_sha[s] for s in self.ordre[self._pos(a) + 1:self._pos(b) + 1]]
        if chemin:
            liste = [c for c in liste if any(f == chemin or f.startswith(chemin + "/")
                                             for f in c.fichiers)]
        return list(reversed(liste))


def runs(conclusion="success", noms=REQUISES):
    return {n: {"id": 1, "name": n, "status": "completed", "conclusion": conclusion} for n in noms}


class FauxGitHub:
    depot = "AWallez/portfolio"

    def __init__(self, ci=None, ouvertes=None, panne=False):
        self.ci = ci or {}               # tête → runs
        self.ouvertes = ouvertes or []
        self.panne = panne
        self.appels = 0

    def _appel(self):
        self.appels += 1
        if self.panne:
            raise md.GitHubIndisponible("GitHub injoignable")

    def tete_de_la_demande(self, sha):
        self._appel()
        return f"tete-{sha}"

    def verifications(self, sha):
        self._appel()
        return self.ci.get(sha, runs())

    def demandes_ouvertes(self):
        self._appel()
        return self.ouvertes


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self._orig = (md.INFRA, md.ETAT, md.VERROU)
        md.INFRA, md.ETAT, md.VERROU = d, d / "etat.json", d / "verrou"
        self.notifs, self.deploiements = [], []

    def tearDown(self):
        md.INFRA, md.ETAT, md.VERROU = self._orig
        self.tmp.cleanup()

    def ctx(self, git, github=None, revisions=None, modes=None):
        etat = md.lire_etat()
        etat["modes"].update(modes or {})
        md.ecrire_etat(etat)        # les commandes relisent l'état sur le disque
        self.revisions = dict(revisions or {c: "base" for c in
                                            ("portfolio-web", "portfolio-api", "portfolio-admin")})
        return md.Contexte(git, github or FauxGitHub(), etat, REQUISES,
                           lire_revision=lambda c: self.revisions.get(c))

    def notif(self, titre, message, tags):
        self.notifs.append((titre, message))

    def deployer_ok(self, git):
        def deployer(apps):
            self.deploiements.append(apps)
            for a in apps:
                self.revisions[md.PAR_ID[a].conteneur] = git.ordre[-1]
            git.tete = git.ordre[-1]
            return 0
        return deployer


class RaisonDuRisque(unittest.TestCase):
    def test_correctif_de_dependabot_sur_les_seuls_paquets(self):
        c = bot("a", ["backend/package.json", "backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))
        self.assertIsNone(md.raison_risque(c))

    def test_mineure_acceptee(self):
        c = bot("a", ["frontend/package-lock.json"], ("vite", "8.3.5", "8.4.2"), type_="minor")
        self.assertIsNone(md.raison_risque(c))

    def test_workflows_acceptes(self):
        c = bot("a", [".github/workflows/ci.yml"], ("actions/setup-node", "7.1.0", "7.2.0"))
        self.assertIsNone(md.raison_risque(c))

    def test_commit_ecrit_a_la_main(self):
        self.assertEqual(md.raison_risque(humain("a", ["backend/package.json"])), "commit écrit à la main")

    def test_autre_fichier_refuse(self):
        c = bot("a", ["backend/Dockerfile"], ("node", "22-alpine", "26-alpine"))
        self.assertIn("backend/Dockerfile", md.raison_risque(c))

    def test_majeure_refusee(self):
        c = bot("a", ["admin/package.json"], ("@fastify/static", "10.1.8", "11.0.0"), type_="major")
        self.assertEqual(md.raison_risque(c), "version majeure")

    def test_type_absent(self):
        c = md.Commit("a", md.DEPENDABOT, "", "t", "pas de bloc", ["admin/package.json"])
        self.assertEqual(md.raison_risque(c), "type de mise à jour illisible")

    def test_auteur_dependabot_imite_par_le_nom_seul(self):
        c = humain("a", ["admin/package.json"])
        c.titre = "chore(deps): bump"
        self.assertIsNotNone(md.raison_risque(c))


class Paquets(unittest.TestCase):
    def test_groupe_et_doublons(self):
        texte = ("Updates `node` from 22-alpine to 26-alpine\nUpdates `node` from 22-alpine to 26-alpine\n"
                 "Updates `vite` from 8.3.5 to 8.4.2\n")
        self.assertEqual(md.paquets(texte), [["node", "22-alpine", "26-alpine"], ["vite", "8.3.5", "8.4.2"]])

    def test_une_seule_dependance(self):
        texte = "Bumps [cross-spawn](https://github.com/x/y) from 7.0.6 to 7.1.2.\n"
        self.assertEqual(md.paquets(texte), [["cross-spawn", "7.0.6", "7.1.2"]])

    def test_ecart(self):
        self.assertEqual(md.ecart("10.1.8", "11.0.0"), "majeure")
        self.assertEqual(md.ecart("8.3.5", "8.4.2"), "mineure")
        self.assertEqual(md.ecart("7.0.6", "7.0.9"), "corrective")
        self.assertEqual(md.ecart("22-alpine", "26-alpine"), "majeure")


class EtatCI(unittest.TestCase):
    def test_tout_vert(self):
        self.assertEqual(md.etat_ci(runs(), REQUISES), "verte")

    def test_une_rouge(self):
        r = runs()
        r[REQUISES[1]]["conclusion"] = "failure"
        self.assertEqual(md.etat_ci(r, REQUISES), "rouge")

    def test_manquante_ou_en_cours(self):
        self.assertEqual(md.etat_ci(runs(noms=REQUISES[:3]), REQUISES), "en cours")
        r = runs()
        r[REQUISES[0]]["status"] = "in_progress"
        self.assertEqual(md.etat_ci(r, REQUISES), "en cours")

    def test_sautee_compte_comme_passee(self):
        self.assertEqual(md.etat_ci(runs("skipped"), REQUISES), "verte")

    def test_noms_lus_dans_ci_yml(self):
        self.assertEqual(md.verifications_requises(), REQUISES)


class Planifier(Base):
    def plans(self, git, **kw):
        return {p.app.id: p for p in md.planifier(self.ctx(git, **kw), avec_ci=True)}

    def test_correctif_vert_part_seul(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))])
        p = self.plans(git)
        self.assertTrue(p["api"].part_seule)
        self.assertTrue(p["web"].a_jour)
        self.assertTrue(p["admin"].a_jour)

    def test_mode_manuel(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))])
        p = self.plans(git, modes={"api": "manuel"})
        self.assertFalse(p["api"].part_seule)
        self.assertEqual(p["api"].raisons, ["mode manuel"])

    def test_commit_a_la_main_dans_l_appli(self):
        git = FauxGit([bot("c1", ["admin/package.json"], ("glob", "14.0.3", "14.0.9")),
                       humain("c2", ["admin/src/server.ts"])])
        p = self.plans(git)
        self.assertFalse(p["admin"].part_seule)
        self.assertIn("c2 : commit écrit à la main", p["admin"].raisons)

    def test_commit_non_sur_d_une_autre_appli_bloque_tout(self):
        """deploy.sh api tirerait aussi le commit du site : on n'y va pas seul."""
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3")),
                       humain("c2", ["infra/Caddyfile"])])
        p = self.plans(git)
        self.assertFalse(p["api"].part_seule)
        self.assertIn("c2 partirait avec (commit écrit à la main)", p["api"].raisons)

    def test_migration_non_sure_bloque_tout(self):
        """La migration tourne à chaque déploiement, même du site."""
        git = FauxGit([bot("c1", ["frontend/package-lock.json"], ("vite", "8.3.5", "8.4.2")),
                       humain("c2", ["backend/db/migrations/012.sql"])])
        p = self.plans(git)
        self.assertFalse(p["web"].part_seule)
        self.assertIn("c2 partirait avec (commit écrit à la main)", p["web"].raisons)

    def test_majeure_d_une_autre_appli_ne_bloque_pas(self):
        """deploy.sh api tire la majeure du CRM, mais ne reconstruit pas le CRM."""
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3")),
                       bot("c2", ["admin/package.json"], ("@fastify/static", "10.1.8", "11.0.0"),
                           type_="major")])
        p = self.plans(git)
        self.assertTrue(p["api"].part_seule)
        self.assertFalse(p["admin"].part_seule)

    def test_commit_deja_tire_d_une_autre_appli_ne_bloque_pas(self):
        """Tiré par un déploiement précédent : deploy.sh ne le rejouera pas."""
        git = FauxGit([humain("c1", ["frontend/src/App.tsx"]),
                       bot("c2", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))], tete="c1")
        p = self.plans(git, revisions={"portfolio-web": "base", "portfolio-api": "c1",
                                       "portfolio-admin": "c1"})
        self.assertTrue(p["api"].part_seule)
        self.assertFalse(p["web"].part_seule)

    def test_ci_rouge(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))])
        p = self.plans(git, github=FauxGitHub(ci={"tete-c1": runs("failure")}))
        self.assertFalse(p["api"].part_seule)
        self.assertIn("c1 : CI rouge", p["api"].raisons)

    def test_github_injoignable(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))])
        p = self.plans(git, github=FauxGitHub(panne=True))
        self.assertFalse(p["api"].part_seule)
        self.assertIn("c1 : CI non vérifiable", p["api"].raisons)

    def test_version_en_service_inconnue(self):
        git = FauxGit([])
        p = self.plans(git, revisions={"portfolio-web": None, "portfolio-api": "base",
                                       "portfolio-admin": "base"})
        self.assertEqual(p["web"].raisons, ["version en service inconnue"])
        self.assertFalse(p["web"].a_jour)

    def test_ci_definitive_gardee_en_cache(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))])
        gh = FauxGitHub()
        ctx = self.ctx(git, github=gh)
        md.planifier(ctx, avec_ci=True)
        n = gh.appels
        md.planifier(ctx, avec_ci=True)
        self.assertEqual(gh.appels, n)


class Matin(Base):
    def test_deploie_et_previent(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3")),
                       bot("c2", ["admin/web/package-lock.json"], ("vite", "8.3.5", "8.4.2"), type_="minor")])
        ctx = self.ctx(git)
        code = md.cmd_matin(ctx, deployer=self.deployer_ok(git), notif=self.notif)
        self.assertEqual(code, 0)
        self.assertEqual(self.deploiements, [["api", "admin"]])
        self.assertEqual(self.notifs[0][0], "Portfolio : correctifs en ligne")
        self.assertIn("fastify 5.6.1 → 5.6.3", self.notifs[0][1])
        etat = json.loads(md.ETAT.read_text(encoding="utf-8"))
        self.assertEqual([d["app"] for d in etat["matin"]["deployes"]], ["api", "admin"])

    def test_rien_a_faire(self):
        git = FauxGit([])
        self.assertEqual(md.cmd_matin(self.ctx(git), deployer=self.deployer_ok(git), notif=self.notif), 0)
        self.assertEqual((self.deploiements, self.notifs), ([], []))

    def test_echec_signale(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))])
        code = md.cmd_matin(self.ctx(git), deployer=lambda apps: 1, notif=self.notif)
        self.assertEqual(code, 1)
        self.assertEqual(self.notifs[0][0], "Portfolio : déploiement du matin en échec")

    def test_attente_signalee_une_seule_fois(self):
        git = FauxGit([bot("c1", ["admin/package.json"], ("@fastify/static", "10.1.8", "11.0.0"),
                           type_="major")])
        for _ in range(2):
            md.cmd_matin(self.ctx(git), deployer=self.deployer_ok(git), notif=self.notif)
        self.assertEqual(len(self.notifs), 1)
        self.assertEqual(self.notifs[0][0], "Portfolio : des mises à jour t'attendent")
        self.assertIn("@fastify/static 10.1.8 → 11.0.0 (version majeure)", self.notifs[0][1])
        self.assertEqual(self.deploiements, [])

    def test_commit_a_la_main_laisse_a_check_drift(self):
        git = FauxGit([humain("c1", ["backend/src/app.ts"])])
        md.cmd_matin(self.ctx(git), deployer=self.deployer_ok(git), notif=self.notif)
        self.assertEqual((self.deploiements, self.notifs), ([], []))

    def test_panne_de_github_ni_deploiement_ni_alerte(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))])
        md.cmd_matin(self.ctx(git, github=FauxGitHub(panne=True)),
                     deployer=self.deployer_ok(git), notif=self.notif)
        self.assertEqual((self.deploiements, self.notifs), ([], []))

    def test_verrou_exclusif(self):
        with md.verrou(True, 0) as premier, md.verrou(True, 0) as second, md.verrou(False, 0) as lecteur:
            self.assertEqual((premier, second, lecteur), (True, False, False))

    def test_lecteurs_ensemble(self):
        with md.verrou(False, 0) as a, md.verrou(False, 0) as b:
            self.assertEqual((a, b), (True, True))


class ModeEtDeployer(Base):
    def test_mode_lu_apres_le_verrou(self):
        """Un mode changé pendant qu'un relevé tournait n'est pas écrasé."""
        git = FauxGit([])
        ctx = self.ctx(git)
        md.cmd_mode(self.ctx(git), "admin", "manuel")
        md.cmd_releve(ctx, sortie=io.StringIO())
        self.assertEqual(md.lire_etat()["modes"], {"admin": "manuel"})

    def test_matin_respecte_un_mode_change_entre_temps(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))])
        ctx = self.ctx(git)
        md.cmd_mode(self.ctx(git), "api", "manuel")
        md.cmd_matin(ctx, deployer=self.deployer_ok(git), notif=self.notif)
        self.assertEqual(self.deploiements, [])

    def test_mode(self):
        git = FauxGit([])
        self.assertEqual(md.cmd_mode(self.ctx(git), "web", "manuel"), 0)
        self.assertEqual(md.lire_etat()["modes"], {"web": "manuel"})

    def test_deployer_a_la_demande(self):
        git = FauxGit([humain("c1", ["admin/src/server.ts"])])
        code = md.cmd_deployer(self.ctx(git), ["admin"], deployer=self.deployer_ok(git))
        self.assertEqual(code, 0)
        self.assertEqual(md.lire_etat()["derniere_action"]["echecs"], [])

    def test_deployer_echec(self):
        git = FauxGit([humain("c1", ["admin/src/server.ts"])])
        self.assertEqual(md.cmd_deployer(self.ctx(git), ["admin"], deployer=lambda a: 1), 1)
        self.assertEqual(md.lire_etat()["derniere_action"]["echecs"], ["admin"])


class Section(unittest.TestCase):
    """Le rangement de la fenêtre des mises à jour et le compte de la carte."""
    def plan(self, attente=(), raisons=(), en_service="base"):
        return md.Plan(md.PAR_ID["api"], en_service, "auto", list(attente), list(raisons))

    def dem(self, genre, ci="verte"):
        return {"genre": genre, "ci": ci}

    def test_a_jour(self):
        self.assertEqual(md.section(self.plan(), [], False), "ok")

    def test_correctifs_prets(self):
        self.assertEqual(md.section(self.plan(attente=["c1"]), [], False), "nuit")

    def test_correctifs_mais_echec_ce_matin(self):
        self.assertEqual(md.section(self.plan(attente=["c1"]), [], True), "faire")

    def test_en_attente_d_un_geste(self):
        self.assertEqual(md.section(self.plan(attente=["c1"], raisons=["mode manuel"]), [], False), "faire")

    def test_majeure_ou_image_ouverte(self):
        self.assertEqual(md.section(self.plan(), [self.dem("majeure")], False), "faire")
        self.assertEqual(md.section(self.plan(), [self.dem("image")], False), "faire")

    def test_correctifs_ouverts(self):
        self.assertEqual(md.section(self.plan(), [self.dem("correctifs", "en cours")], False), "savoir")
        self.assertEqual(md.section(self.plan(), [self.dem("correctifs", "rouge")], False), "faire")

    def test_version_en_service_inconnue(self):
        self.assertEqual(md.section(self.plan(en_service=None), [], False), "faire")


def pr(numero, branche, corps, auto=False, tete="t"):
    return {"number": numero, "title": f"bump {numero}", "html_url": f"https://x/{numero}",
            "created_at": "2026-12-15T12:16:00Z", "head": {"ref": branche, "sha": tete},
            "body": corps, "auto_merge": {"merge_method": "squash"} if auto else None,
            "user": {"login": "dependabot[bot]"}}


class Releve(Base):
    def test_export(self):
        git = FauxGit([bot("c1", ["backend/package-lock.json"], ("fastify", "5.6.1", "5.6.3"))])
        lock = json.dumps({"packages": {"node_modules/react": {"version": "19.2.4"},
                                        "node_modules/vite": {"version": "8.4.2"},
                                        "node_modules/tailwindcss": {"version": "4.3.5"},
                                        "node_modules/fastify": {"version": "5.6.1"}}})
        for d in ("frontend", "backend", "admin", "admin/web"):
            git.fichiers[("base", f"{d}/package-lock.json")] = lock
        for f in ("backend/Dockerfile", "admin/Dockerfile"):
            git.fichiers[("base", f)] = "FROM node:22-alpine AS build\n"
        ouvertes = [
            pr(20, "dependabot/npm_and_yarn/admin/majeures-2621be21a9",
               "Updates `@fastify/static` from 10.1.8 to 11.0.0"),
            pr(15, "dependabot/docker/admin/images-15b47ef064",
               "Bumps the images group with 1 update in the /admin directory: node.\n"
               "Bumps the images group with 1 update in the /backend directory: node.\n"
               "Bumps the images group with 1 update in the /frontend directory: node.\n"
               "Updates `node` from 22-alpine to 26-alpine", tete="t15"),
            pr(16, "dependabot/github_actions/correctifs-321546ba53",
               "Bumps the correctifs group with 1 update: actions/setup-node.", auto=True),
            pr(23, "dependabot/npm_and_yarn/admin/web/cross-spawn-7.1.3",
               "Bumps [cross-spawn](https://x) from 7.1.2 to 7.1.3."),
        ]
        gh = FauxGitHub(ouvertes=ouvertes, ci={"t15": runs("failure")})
        sortie = io.StringIO()
        md.cmd_releve(self.ctx(git, github=gh), sortie=sortie)
        e = json.loads(sortie.getvalue())
        apps = {a["id"]: a for a in e["apps"]}
        self.assertEqual(e["version"], 1)
        self.assertEqual(e["depot"], "https://github.com/AWallez/portfolio")
        self.assertFalse(e["occupe"])
        self.assertTrue(apps["api"]["part_seule"])
        self.assertEqual(apps["api"]["attente"][0]["paquets"], [["fastify", "5.6.1", "5.6.3"]])
        self.assertEqual(apps["web"]["cadres"], [["React", "19.2.4"], ["Vite", "8.4.2"], ["Tailwind", "4.3.5"]])
        self.assertEqual(apps["api"]["cadres"], [["Fastify", "5.6.1"], ["Node", "22"]])
        self.assertEqual([d["numero"] for d in apps["admin"]["demandes"]], [20, 15, 23])
        self.assertEqual([d["numero"] for d in apps["web"]["demandes"]], [15])
        genres = {d["numero"]: (d["genre"], d["ci"]) for d in apps["admin"]["demandes"]}
        self.assertEqual(genres, {20: ("majeure", "verte"), 15: ("image", "rouge"), 23: ("correctifs", "verte")})
        self.assertEqual([(d["numero"], d["fusion_auto"]) for d in e["autres"]], [(16, True)])
        self.assertEqual({a["id"]: (a["conteneur"], a["etat"]) for a in e["apps"]},
                         {"web": ("portfolio-web", "faire"), "api": ("portfolio-api", "nuit"),
                          "admin": ("portfolio-admin", "faire")})

    def test_github_injoignable(self):
        git = FauxGit([])
        sortie = io.StringIO()
        ctx = self.ctx(git, github=FauxGitHub(panne=True))
        md.cmd_releve(ctx, sortie=sortie)
        e = json.loads(sortie.getvalue())
        self.assertEqual(e["github"], "GitHub injoignable")
        self.assertTrue(all(a["a_jour"] for a in e["apps"]))

    def test_deploiement_en_cours(self):
        git = FauxGit([])
        ctx = self.ctx(git)
        sortie = io.StringIO()
        with md.verrou(True, 0):
            md.cmd_releve(ctx, sortie=sortie)
        self.assertTrue(json.loads(sortie.getvalue())["occupe"])
        self.assertNotIn(("fetch", "--quiet", "origin"), git.appels)


if __name__ == "__main__":
    unittest.main()
