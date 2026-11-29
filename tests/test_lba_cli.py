#!/usr/bin/env python3
"""Tests bin/lba — verrouille la construction d'URL (encodage des segments de
PATH) + --list/--schema. Gate Bertillon (2026-07-22, M2 plan_9d722ce9) :
- URL-encoding manquant sur code/tiers_id/famille (même classe que e63bc22)
- zéro test existant

bin/lba n'a pas d'extension .py -> chargé via importlib.util.spec_from_file_location
(même pattern que les autres tests de bin/ dans ce repo, cf tests/test_relay_no_response_repro.py
pour bin/ubik). _get est monkeypatché pour capturer (path, params) sans appel réseau réel.
"""
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from importlib.machinery import SourceFileLoader

HERE = os.path.dirname(os.path.realpath(__file__))
BIN_LBA = os.path.join(HERE, "..", "bin", "lba")

# bin/lba n'a pas d'extension .py -> spec_from_file_location() seul ne
# détecte pas de loader (retourne None) ; on doit lui donner un SourceFileLoader
# explicite pour qu'il compile/exécute le fichier comme du Python.
_loader = SourceFileLoader("lba_cli", BIN_LBA)
spec = importlib.util.spec_from_loader("lba_cli", _loader)
lba_cli = importlib.util.module_from_spec(spec)
_loader.exec_module(lba_cli)

# Session obligatoire (2026-09-25) : _exec mint désormais un JWT pour TOUT
# tool. Hors tests dédiés au ticket-exchange (qui remplacent eux-mêmes
# _mint_cli_session_jwt), aucun appel réseau : mint factice + cache désactivé
# (sinon un JWT mis en cache — y compris un vrai JWT d'un appel live récent — fuirait dans les tests).
lba_cli._mint_cli_session_jwt = lambda agent_id: "test-jwt"
lba_cli._cached_session_jwt = lambda agent_id: lba_cli._mint_cli_session_jwt(agent_id)


class CapturedGet(Exception):
    """Utilisé pour court-circuiter _get et récupérer (path, params) sans HTTP."""

    def __init__(self, path, params):
        self.path = path
        self.params = params


class TestUrlEncoding(unittest.TestCase):
    def setUp(self):
        self._orig_get = lba_cli._get

        def fake_get(path, params):
            raise CapturedGet(path, params)

        lba_cli._get = fake_get

    def tearDown(self):
        lba_cli._get = self._orig_get

    def _captured_path(self, tool, args):
        with self.assertRaises(CapturedGet) as ctx:
            lba_cli._exec(tool, args)
        return ctx.exception.path

    def test_client_fiche_encodes_special_char_in_code(self):
        # code contenant '/' — doit être encodé (safe=""), pas casser le path.
        path = self._captured_path("lba_client_fiche", {
            "code": "AB/12", "date_from": "2026-01-01", "date_to": "2026-07-22"})
        self.assertEqual(path, "/api/bacchus/client/AB%2F12/fiche")

    def test_client_simulateur_prix_encodes_both_segments(self):
        path = self._captured_path("lba_client_simulateur_prix", {
            "code": "P 213", "famille": "VINS&SPIRITUEUX"})
        self.assertIn("P%20213", path)
        self.assertIn("VINS%26SPIRITUEUX", path)

    def test_client_extrait_compte_encodes_tiers_id(self):
        # tiers_id passe par _seg même si int côté schéma (str() défensif).
        path = self._captured_path("lba_client_extrait_compte", {"tiers_id": 2172})
        self.assertEqual(path, "/api/bacchus/client/tiers/2172/extrait-compte")

    def test_client_recouvrement_statut_plain_code_unchanged(self):
        # code sans caractère spécial : pas de sur-encodage inattendu.
        path = self._captured_path("lba_client_recouvrement_statut", {"code": "P213"})
        self.assertEqual(path, "/api/bacchus/client/P213/recouvrement-statut")


class TestAnalyticsExplorerConfirmGate(unittest.TestCase):
    """Finding bloquant Orion (gate mission #10, plan_62b0cc3b, commit 6dd97c3) :
    le RBAC backend LBA-DESKTOP (ca8ee3c) qui rejette confirm absent/false n'est
    PAS ENCORE déployé — jusque-là ce gate CLI est la SEULE protection réelle
    contre un appel confirm=false exploitable en direct (curl confirm=false a
    été vérifié renvoyer 200 avec des données CA/marge/cashflow réelles sur le
    serveur live actuel). `bool(_req(args, "confirm"))` ne rejetait QUE
    l'absence du champ, jamais confirm=false explicite — corrigé en un rejet
    explicite `args.get("confirm") is not True`, avant tout appel réseau, même
    position/pattern que le check générique _CONFIRMATION_REQUIRED_TOOLS."""

    def setUp(self):
        self._orig_get = lba_cli._get

        def _boom(path, params, headers=None, timeout=30):
            raise AssertionError("_get ne doit JAMAIS être appelé sans confirm=True strict")

        lba_cli._get = _boom

    def tearDown(self):
        lba_cli._get = self._orig_get

    def test_confirm_false_explicit_is_rejected_before_network_call(self):
        with self.assertRaises(lba_cli.LbaCliError):
            lba_cli._exec("lba_analytics_explorer", {"agent_id": "test-agent", "confirm": False})

    def test_confirm_absent_is_rejected_before_network_call(self):
        with self.assertRaises(lba_cli.LbaCliError):
            lba_cli._exec("lba_analytics_explorer", {"agent_id": "test-agent"})

    def test_confirm_string_true_is_rejected_not_a_shortcut(self):
        # "true" (string) ne doit jamais être accepté comme équivalent du bool True.
        with self.assertRaises(lba_cli.LbaCliError):
            lba_cli._exec("lba_analytics_explorer", {"agent_id": "test-agent", "confirm": "true"})

    def test_confirm_true_proceeds_and_forwards_confirm_true(self):
        captured = {}

        def fake_get(path, params, headers=None, timeout=30):
            captured["path"] = path
            captured["params"] = params
            return "{}"

        lba_cli._get = fake_get
        lba_cli._exec("lba_analytics_explorer", {"agent_id": "test-agent", "confirm": True})
        self.assertEqual(captured["path"], "/api/bacchus/analytics/explorer")
        self.assertIs(captured["params"]["confirm"], True)
        self.assertEqual(captured["params"]["agent_id"], "test-agent")


class TestRechercheEntreprises(unittest.TestCase):
    """lba_recherche_entreprises (sourcing prospection, Phase 0 coût zéro,
    2026-09-04) — verrouille le path et le passthrough des query params vers
    /api/bacchus/recherche/entreprises."""

    def setUp(self):
        self._orig_get = lba_cli._get

        def fake_get(path, params):
            raise CapturedGet(path, params)

        lba_cli._get = fake_get

    def tearDown(self):
        lba_cli._get = self._orig_get

    def test_dispatch_path_and_params_passthrough(self):
        with self.assertRaises(CapturedGet) as ctx:
            lba_cli._exec("lba_recherche_entreprises", {
                "activite_principale": "56.10A", "departement": "69", "per_page": 10})
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/recherche/entreprises")
        self.assertEqual(cap.params["activite_principale"], "56.10A")
        self.assertEqual(cap.params["departement"], "69")
        self.assertEqual(cap.params["per_page"], 10)

    def test_defaults_etat_administratif_actif_et_pagination(self):
        with self.assertRaises(CapturedGet) as ctx:
            lba_cli._exec("lba_recherche_entreprises", {})
        cap = ctx.exception
        self.assertEqual(cap.params["etat_administratif"], "A")
        self.assertEqual(cap.params["page"], 1)
        self.assertEqual(cap.params["per_page"], 25)


class TestDropcontactEnrichir(unittest.TestCase):
    """lba_dropcontact_enrichir/lba_dropcontact_resultat (Phase 1 prospection,
    2026-09-04) — verrouille le path POST et le passthrough des contacts,
    et l'encodage du request_id sur le GET résultat."""

    def setUp(self):
        self._orig_post = lba_cli._post
        self._orig_get = lba_cli._get

        def fake_post(path, payload, headers=None):
            raise CapturedPost(path, payload)

        def fake_get(path, params):
            raise CapturedGet(path, params)

        lba_cli._post = fake_post
        lba_cli._get = fake_get

    def tearDown(self):
        lba_cli._post = self._orig_post
        lba_cli._get = self._orig_get

    def test_enrichir_post_path_et_contacts_passthrough(self):
        contacts = [{"first_name": "Jean", "last_name": "Dupont", "company": "Bar Le Central"}]
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_dropcontact_enrichir", {"contacts": contacts})
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/dropcontact/enrichir")
        self.assertEqual(cap.payload["contacts"], contacts)

    def test_resultat_encodes_request_id(self):
        with self.assertRaises(CapturedGet) as ctx:
            lba_cli._exec("lba_dropcontact_resultat", {"request_id": "abc/123"})
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/dropcontact/resultat/abc%2F123")


class CapturedPatch(Exception):
    """Utilisé pour court-circuiter _patch et récupérer (path, payload) sans HTTP."""

    def __init__(self, path, payload):
        self.path = path
        self.payload = payload


class TestVisiteModifierSource(unittest.TestCase):
    """source='cr_live' (2026-07-27, t_fe0e6a0b98 suite) doit partir en QUERY
    PARAM sur l'URL PATCH, jamais dans le body — cf plan/lba_api.py::
    me_update_evenement où `source` est un paramètre de fonction séparé de
    `payload: dict` (donc résolu par FastAPI comme query param, pas Body)."""

    def setUp(self):
        self._orig_patch = lba_cli._patch
        self._orig_auth = lba_cli._auth_headers

        def fake_patch(path, payload, headers=None):
            raise CapturedPatch(path, payload)

        # lba_visite_modifier est un tool GRAPH/TODO (auth réelle exigée,
        # ticket-exchange réseau) — sans ce mock, _exec échoue avant même
        # d'atteindre _patch (HTTP 403, pas de seat business pour ce test).
        lba_cli._patch = fake_patch
        lba_cli._auth_headers = lambda tool, agent_id: {}

    def tearDown(self):
        lba_cli._patch = self._orig_patch
        lba_cli._auth_headers = self._orig_auth

    def _captured(self, args):
        with self.assertRaises(CapturedPatch) as ctx:
            lba_cli._exec("lba_visite_modifier", args)
        return ctx.exception

    def test_source_cr_live_appended_as_query_param(self):
        cap = self._captured({"es_id": 42, "observations": "texte en cours", "source": "cr_live"})
        self.assertEqual(cap.path, "/api/me/evenements/42?source=cr_live")
        self.assertNotIn("source", cap.payload)  # jamais dans le body

    def test_source_absent_by_default_unchanged_path(self):
        cap = self._captured({"es_id": 42, "observations": "modification manuelle"})
        self.assertEqual(cap.path, "/api/me/evenements/42")
        self.assertNotIn("source", cap.payload)


class CapturedPost(Exception):
    """Utilisé pour court-circuiter _post et récupérer (path, payload) sans HTTP."""

    def __init__(self, path, payload):
        self.path = path
        self.payload = payload


class TestT19HarmonisationAppliquerCodeArticle(unittest.TestCase):
    """code_article (mission plan_86fc8ff8, 2026-08-04) : payload transmis à la
    route backend /api/bacchus/tarifs/t19-harmonisation/appliquer DOIT refléter
    EXACTEMENT le contrat déjà câblé côté LBA-DESKTOP (commit 246e1e3) — même
    nom de champ (code_article), sous_famille=None quand code_article est
    fourni seul, aucune invention d'un contrat CLI distinct."""

    def setUp(self):
        self._orig_post = lba_cli._post

        def fake_post(path, payload, headers=None):
            raise CapturedPost(path, payload)

        lba_cli._post = fake_post

    def tearDown(self):
        lba_cli._post = self._orig_post

    def _captured(self, args):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_tarifs_t19_harmonisation_appliquer", args)
        return ctx.exception

    def test_code_article_seul_transmet_sous_famille_none(self):
        cap = self._captured({
            "agent_id": "22fcf4a5-agent-1", "code_article": "3442",
            "r1_cible": 0.15, "confirm": True,
        })
        self.assertEqual(cap.path, "/api/bacchus/tarifs/t19-harmonisation/appliquer")
        self.assertEqual(cap.payload["code_article"], "3442")
        self.assertIsNone(cap.payload["sous_famille"])
        self.assertEqual(cap.payload["r1_cible"], 0.15)
        self.assertEqual(cap.payload["r2_cible"], 0.0)  # défaut
        self.assertTrue(cap.payload["confirm"])

    def test_sous_famille_seule_transmet_code_article_none(self):
        """Non-régression du mode historique : code_article absent -> None
        transmis explicitement (pas un champ manquant côté payload)."""
        cap = self._captured({
            "agent_id": "22fcf4a5-agent-1", "sous_famille": "BLONDE",
            "r1_cible": 0.15, "confirm": True,
        })
        self.assertEqual(cap.payload["sous_famille"], "BLONDE")
        self.assertIsNone(cap.payload["code_article"])

    def test_num_tarif_cible_et_r2_cible_defauts_inchanges_en_mode_article(self):
        cap = self._captured({
            "agent_id": "22fcf4a5-agent-1", "code_article": "3442", "r1_cible": 0.0, "confirm": True,
        })
        self.assertEqual(cap.payload["num_tarif_cible"], 18)
        self.assertEqual(cap.payload["r2_cible"], 0.0)


class TestAvoirBatch(unittest.TestCase):
    """Gap arsenal Bacchus signalé par Ivan (plan_1ed88719, carte
    t_726cd48936) — même famille de gap que TestAchatsBlDeduireTaxesCalculees
    ci-dessous (backend bacchus_avoir_tools.py déjà en prod depuis
    t_281b5f6f96/plan_856a0f64, mais lba_avoir_batch_simuler/creer jamais
    câblés dans ce registre CLI — 0 résultat, Bacchus ne pouvait pas les
    appeler malgré les routes HTTP fonctionnelles)."""

    def setUp(self):
        self._orig_post = lba_cli._post

        def fake_post(path, payload, headers=None):
            raise CapturedPost(path, payload)

        lba_cli._post = fake_post

    def tearDown(self):
        lba_cli._post = self._orig_post

    CORRECTIONS = [
        {"num_piece": 26005171, "code_client": "2414", "code_article": "1155",
         "quantite": 7.0, "prix_corrige": 1.5, "sens": "complement",
         "type_operation": "correction_erreur"},
        {"num_piece": 26005417, "code_client": "2414", "code_article": "1200",
         "quantite": 3.0, "prix_corrige": 2.5, "sens": "avoir",
         "type_operation": "harmonisation_prix_cible"},
    ]

    def test_batch_simuler_path_et_corrections_passthrough(self):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_avoir_batch_simuler", {"corrections": self.CORRECTIONS})
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/avoirs/batch/simuler")
        self.assertEqual(cap.payload["corrections"], self.CORRECTIONS)

    def test_batch_creer_transmet_confirm_et_agent_id(self):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_avoir_batch_creer", {
                "corrections": self.CORRECTIONS, "confirm": True,
                "agent_id": "22fcf4a5-agent-1",
            })
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/avoirs/batch/creer")
        self.assertEqual(cap.payload["corrections"], self.CORRECTIONS)
        self.assertTrue(cap.payload["confirm"])
        self.assertEqual(cap.payload["agent_id"], "22fcf4a5-agent-1")


class TestPieceVentePrixNegocie(unittest.TestCase):
    """Mission 4/4 (t_fcef8eac92, plan_b3838858) — câblage bin/lba pour
    lba_piece_vente_prix_negocie_simuler/creer, même gap potentiel que
    TestAvoirBatch ci-dessus (backend bacchus_piece_vente_prix_negocie_tools.py
    déjà en prod, doctrine câblage complet : ne pas oublier ce registre)."""

    def setUp(self):
        self._orig_post = lba_cli._post

        def fake_post(path, payload, headers=None):
            raise CapturedPost(path, payload)

        lba_cli._post = fake_post

    def tearDown(self):
        lba_cli._post = self._orig_post

    LIGNE_NEGOCIEE = {"code_article": "ART1", "quantite": 5, "prix_unitaire": 3.6667}
    LIGNE_CATALOGUE = {"code_article": "ART2", "quantite": 2}

    def test_simuler_path_et_lignes_passthrough(self):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_piece_vente_prix_negocie_simuler", {
                "code_client": "2362", "lignes": [self.LIGNE_NEGOCIEE, self.LIGNE_CATALOGUE],
            })
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/pieces-vente/prix-negocie/simuler")
        self.assertEqual(cap.payload["code_client"], "2362")
        self.assertEqual(cap.payload["lignes"], [self.LIGNE_NEGOCIEE, self.LIGNE_CATALOGUE])

    def test_creer_transmet_ref_externe_confirm_et_agent_id(self):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_piece_vente_prix_negocie_creer", {
                "code_client": "2362", "ref_externe": "PVN-MESNIL-1",
                "lignes": [self.LIGNE_NEGOCIEE], "confirm": True,
                "agent_id": "22fcf4a5-agent-1",
            })
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/pieces-vente/prix-negocie/creer")
        self.assertEqual(cap.payload["code_client"], "2362")
        self.assertEqual(cap.payload["ref_externe"], "PVN-MESNIL-1")
        self.assertEqual(cap.payload["lignes"], [self.LIGNE_NEGOCIEE])
        self.assertTrue(cap.payload["confirm"])
        self.assertEqual(cap.payload["agent_id"], "22fcf4a5-agent-1")


class TestAchatsBlDeduireTaxesCalculees(unittest.TestCase):
    """P1 signalé Ivan via Pierre (msg_ref=91571b5f3457, plan_b4be7a9b) : le
    tool n'était jamais câblé dans le registre CLI (0 résultat sur `deduire`
    dans bin/lba avant ce commit — diagnostic confirmé ledger l_a1165b0613).
    Verrouille le contrat POST exact attendu côté backend
    (LBA-DESKTOP/plan/bacchus_achats_tools.py:249, DeduireTaxesCalculees)."""

    def setUp(self):
        self._orig_post = lba_cli._post

        def fake_post(path, payload, headers=None):
            raise CapturedPost(path, payload)

        lba_cli._post = fake_post

    def tearDown(self):
        lba_cli._post = self._orig_post

    def _captured(self, args):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_achats_bl_deduire_taxes_calculees", args)
        return ctx.exception

    def test_transmet_code_article_et_prix_incluant_taxes(self):
        cap = self._captured({"code_article": "3337", "prix_incluant_taxes": 12.5})
        self.assertEqual(cap.path, "/api/bacchus/achats/facturation/deduire-taxes-calculees")
        self.assertEqual(cap.payload, {"code_article": "3337", "prix_incluant_taxes": 12.5})

    def test_code_article_manquant_leve(self):
        with self.assertRaises(lba_cli.LbaCliError):
            lba_cli._exec("lba_achats_bl_deduire_taxes_calculees", {"prix_incluant_taxes": 12.5})

    def test_prix_incluant_taxes_manquant_leve(self):
        with self.assertRaises(lba_cli.LbaCliError):
            lba_cli._exec("lba_achats_bl_deduire_taxes_calculees", {"code_article": "3337"})


class TestCliSurface(unittest.TestCase):
    def test_list_returns_18_tools(self):
        out = subprocess.run(
            [sys.executable, BIN_LBA, "--list"],
            capture_output=True, text=True, timeout=10, check=True,
        )
        tools = json.loads(out.stdout)
        # Historique (18 DATA M2 + 41 Graph/Todo + devis/tarif audit + 9 Teams
        # + 6 Outlook + lba_mail_marquer) documentait 77 -- DRIFT PRÉ-EXISTANT
        # DÉCOUVERT ICI (mission #4 plan_c5ebf394, 2026-08-04) : la baseline
        # RÉELLE avant cette mission était déjà 87 (vérifié via `bin/lba --list`
        # sur HEAD avant tout changement + confirmé par git stash -- ce test
        # échouait déjà 87 != 77 avant ma propre extension, aucun rapport avec
        # les tools que j'ajoute). Le detail exact des tools non comptabilisés
        # dans les 77 documentés n'a pas été ré-audité ligne à ligne ici (hors
        # scope de cette mission, dont le seul livrable est lba_articles_liste)
        # -- signalé au Chef d'Atelier plutôt que corrigé silencieusement.
        # 87 (baseline réelle mesurée) + lba_articles_liste (mission #4,
        # cablage CLI du endpoint backend GET /api/bacchus/articles/liste,
        # mission #1, commit LBA-DESKTOP 9c4a977) + lba_clients_filtre
        # (mission #2, cablage CLI du endpoint backend GET
        # /api/bacchus/clients/filtre, commit LBA-DESKTOP 7ae5d34) = 89
        # (les deux missions du sprint plan_c5ebf394 mergées ensemble sur
        # ubik-mcp main, chacune ajoutant son propre tool CLI).
        # 89 + lba_memoire_save + lba_memoire_recall (LBA MEMORY, plan écrit
        # 2026-08-04, demande explicite Damien — cablage CLI de
        # POST/GET /api/bacchus/memoire/{save,recall}, backend
        # LBA-DESKTOP/plan/bacchus_memoire_tools.py) = 91.
        # DRIFT PRÉ-EXISTANT DÉCOUVERT ICI (plan_9a274922, 2026-08-17,
        # mission wrapper CLI audit-facturation) : la baseline RÉELLE sur
        # HEAD avant cette mission était déjà 102 (`bin/lba --list` +
        # `git stash`, même méthode que le drift du 2026-08-04 ci-dessus),
        # pas 91 — beaucoup de tools ajoutés depuis sans mise à jour de ce
        # test. Non ré-audité ligne à ligne (hors scope, seul livrable ici
        # = lba_audit_facturation) — signalé au Chef d'Atelier plutôt que
        # corrigé silencieusement, même doctrine que le drift précédent.
        # 102 (baseline réelle mesurée) + lba_audit_facturation = 103.
        # 103 + lba_avoir_simuler + lba_avoir_creer (plan_d9a888da, mission
        # Phase 4 — enregistrement CLI des avoirs PrismaSoft, backend
        # LBA-DESKTOP/plan/bacchus_avoir_tools.py déjà livré + gate Orion
        # approuvé) = 105.
        # DRIFT PRÉ-EXISTANT DÉCOUVERT ICI (plan_a7c60f1c, 2026-08-21,
        # mission #4 Import BL) : la baseline RÉELLE sur HEAD avant cette
        # mission était déjà 108 (`bin/lba --list` + `git stash`, même
        # méthode que les drifts précédents ci-dessus), pas 105 — tools
        # ajoutés depuis sans mise à jour de ce test. Non ré-audité ligne à
        # ligne (hors scope, seul livrable ici = les 4 tools Import BL) —
        # signalé au Chef d'Atelier plutôt que corrigé silencieusement,
        # même doctrine que les drifts précédents.
        # 108 (baseline réelle mesurée) + lba_achats_bl_lignes_non_imputees
        # + lba_achats_bl_resoudre_reference + lba_achats_bl_importer_lignes
        # + lba_achats_bl_tracer_resolution_forcee (mission #4, cablage CLI
        # du flux Import BL, backend LBA-DESKTOP/plan/bacchus_achats_
        # tools.py déjà livré mission #3, commit 2dad43e) = 112.
        # + lba_achats_bl_modifier_entete (plan_eb472683, 2026-08-21,
        # mission #4 follow-up Import BL : cablage CLI de
        # modifier_entete_facture_fournisseur, backend prisma-api déjà
        # livré commit cd413a1 — AVERTISSEMENT : le wrapper LBA-DESKTOP/
        # plan/bacchus_achats_tools.py::POST /api/bacchus/achats/
        # facturation/modifier-entete que ce tool appelle N'EXISTE PAS
        # ENCORE (vérifié : grep exhaustif sur le worktree LBA-DESKTOP
        # assigné, 0 résultat) — cet enregistrement CLI seul ne rend PAS
        # le tool fonctionnel bout-en-bout tant que ce wrapper manquant
        # n'est pas livré séparément, cf rapport de mission) = 113.
        # + lba_achats_bl_lire_entete (plan_101221aa, 2026-08-21, mission
        # #3 volet 3 : cablage CLI de lire_entete_facture_fournisseur,
        # lecture pure, backend prisma-api déjà livré commit 2abd423, ET
        # wrapper LBA-DESKTOP déjà livré dans la MÊME vague (commit
        # cbdf231, GET /api/bacchus/achats/facturation/lire-entete) — ce
        # tool EST fonctionnel bout-en-bout dès ce commit, contrairement
        # à l'avertissement ci-dessus sur modifier-entete) = 114.
        # DRIFT PRÉ-EXISTANT DÉCOUVERT ICI (plan_b4be7a9b, 2026-08-25,
        # mission P1 signalé Ivan — deduire-taxes-calculees jamais câblé) :
        # la baseline RÉELLE sur HEAD avant cette mission était déjà 134
        # (`bin/lba --list` + `git stash`, même méthode que tous les drifts
        # précédents ci-dessus), pas 114 — beaucoup de tools ajoutés depuis
        # sans mise à jour de ce test. Non ré-audité ligne à ligne (hors
        # scope, seul livrable ici = lba_achats_bl_deduire_taxes_calculees)
        # — signalé au Chef d'Atelier plutôt que corrigé silencieusement,
        # même doctrine que tous les drifts précédents.
        # 134 (baseline réelle mesurée) + lba_achats_bl_deduire_taxes_
        # calculees (P1 signalé Ivan via Pierre, msg_ref=91571b5f3457 :
        # POST /achats/facturation/deduire-taxes-calculees existait déjà
        # côté backend, ledger l_c6a4e12535, mais n'avait JAMAIS été câblé
        # dans le registre CLI — diagnostic confirmé ledger l_a1165b0613)
        # = 135.
        # BASELINE VÉRIFIÉE (carte t_710b1c78d3, plan_425ab05c, mission #2,
        # 2026-08-26, `bin/lba --list` + `git stash`, même méthode que tous
        # les drifts ci-dessus) : 135 sur HEAD avant cette mission — AUCUN
        # drift détecté cette fois, la valeur documentée correspondait déjà
        # à la réalité. 135 + lba_whatsapp_envoyer (mirroir lba_mail_envoyer,
        # gate d'envoi WhatsApp VERT/ORANGE/ROUGE, backend
        # LBA-DESKTOP/plan/bacchus_whatsapp_envoyer.py déjà livré mission
        # #1, commit LBA-DESKTOP 2fe78ab) = 136.
        # DRIFT PRÉ-EXISTANT DÉCOUVERT ICI (t_eafa2f3ea0, 2026-08-29, audit
        # qualité synthèse Calypso "KPI de visites") : `git stash` + `bin/lba
        # --list` sur HEAD avant cette mission mesure 147, pas 136 — 11 tools
        # ajoutés depuis (commit "Ajoute 7 tools Q&R lecture seule Terrain &
        # Visites / Planning (Tier 1)" notamment) sans mise à jour de ce
        # test. Non ré-audité ligne à ligne (hors scope, seul livrable ici =
        # lba_visites_value_key), signalé au Chef d'Atelier plutôt que
        # corrigé silencieusement, même doctrine que tous les drifts
        # précédents. 147 (baseline réelle mesurée) + lba_visites_value_key
        # (GET /api/me/evenements/value-key, complète les 4 piliers d'une
        # synthèse KPI de visites — cf lba_visites_kpis) = 148.
        # BASELINE VÉRIFIÉE (t_eafa2f3ea0, 2026-08-29, carte "Clients inactifs"
        # scindée de "Clients à relancer") : `git stash` + `bin/lba --list`
        # mesure 148 sur HEAD avant cette mission — AUCUN drift, la valeur
        # documentée correspondait déjà à la réalité. 148 + lba_clients_inactifs
        # (GET /api/me/clients-inactifs, nouveau — clients sans commande sur la
        # période, distinct de lba_clients_sous_visites qui porte sur les
        # visites) = 149.
        # BASELINE VÉRIFIÉE (t_eafa2f3ea0, 2026-08-29, carte "Faire un devis") :
        # `git stash` + `bin/lba --list` mesure 149 sur HEAD avant cette
        # mission — AUCUN drift. 149 + lba_devis_article_prix + lba_devis_generer
        # + lba_devis_envoyer (pont Node vers le code de rendu existant du
        # panel Simulateur, cf plan/devis_bridge/render_devis.mjs) = 152.
        # DRIFT PRÉ-EXISTANT DÉCOUVERT ICI (mission généralisation multi-seat
        # Direction, 2026-08-30, LEAD 1to1) : `git stash` + `bin/lba --list`
        # sur HEAD avant cette mission mesure 162, pas 152 — 10 tools ajoutés
        # depuis sans mise à jour de ce test. Non ré-audité ligne à ligne (hors
        # scope, seul livrable ici = les 4 tools ci-dessous), signalé plutôt
        # que corrigé silencieusement, même doctrine que tous les drifts
        # précédents. 162 (baseline réelle mesurée) + lba_direction_
        # propositions_lister + lba_direction_synthese_lire +
        # lba_connaissances_rechercher + lba_connaissances_ajouter
        # (généralisation multi-seat de l'assistant de direction André DIRIL
        # à tous les collaborateurs LBA — cf LBA-DESKTOP/plan/
        # direction_connaissances_api.py, direction_propositions_api.py) = 166.
        # + lba_historique_rechercher (mission "muscler la base SQL",
        # 2026-08-30 — recherche FTS5 dans la base de connaissance unifiée
        # synchronisée, cf LBA-DESKTOP/plan/direction_knowledge_api.py) = 167.
        # + lba_historique_fil_lire (2026-08-30, ordre Damien "Bacchus doit
        # pouvoir remonter le fil conversationnel Teams" -- GET
        # /api/direction/knowledge/fil, reconstitue un fil en ordre
        # chronologique) = 168.
        # + lba_recherche_entreprises (sourcing prospection Phase 0 coût
        # zéro, arbitrage Damien 2026-09-04, GET /api/bacchus/recherche/
        # entreprises) — décompte réel constaté à 192 AVANT cet ajout (dérive
        # préexistante de ce gate, non liée à ce chantier — signalé, pas
        # corrigé rétroactivement ici au-delà de resynchroniser la valeur) = 193.
        # + lba_dropcontact_enrichir + lba_dropcontact_resultat (Phase 1
        # prospection, abonnement Starter, arbitrage Damien 2026-09-04) = 195.
        # + lba_client_blocage + lba_prospect_corriger_infos +
        # lba_prospect_activation (cluster COMPTE, mission #7 plan
        # Execution Bacchus/LBA — backend déjà existant, LBA-DESKTOP/plan/
        # bacchus_prospect_tools.py : POST /api/bacchus/prospects/{blocage,
        # corriger-infos,activation}) = 198.
        # + lba_referentiel_risque_affecter + lba_referentiel_relance_affecter +
        # lba_referentiel_logistique_documents_affecter +
        # lba_referentiel_etablissement_affecter +
        # lba_referentiel_commercial_divers_affecter (cluster REFERENTIEL,
        # mission #8 plan_62b0cc3b — backend déjà existant, LBA-DESKTOP/plan/
        # bacchus_prospect_tools.py:router_referentiel) = 203.
        # + lba_client_aide_marche + lba_client_aide_marche_simuler +
        # lba_client_aide_marche_creer + lba_client_investissements +
        # lba_client_investissements_article_simuler +
        # lba_client_investissements_article_creer (cluster MARCHE/
        # INVESTISSEMENT, mission #9 plan_62b0cc3b) = 209.
        # + lba_direction_classifier_priorite/responsables/canaux/
        # envois_attente (2026-09-06, carte t_d34e744fe6, gap remonté 2x
        # avant ce sprint — bacchus_direction_tools.py exposait déjà ces
        # 4 endpoints backend, zéro enregistrement CLI) = 213.
        # + lba_litige_motifs + lba_client_litiges + lba_litige_simuler +
        # lba_litige_creer (mission #10, plan_62b0cc3b, backend
        # bacchus_client_tools.py déjà en prod) = 217.
        # + lba_prospection_portefeuille (même mission, backend
        # bacchus_prospection_tools.py déjà en prod) = 218.
        # + lba_capacites_rechercher (2026-09-06, ordre Damien -- auto-connaissance
        # de l'arsenal, recherche lexicale locale zéro réseau dans TOOLS, réflexe
        # anti-"non je ne peux pas" depuis la mémoire du modèle) = 219.
        # + lba_dropcontact_credits (2026-09-06, plan_da103867 Carence 1 --
        # quota/solde Dropcontact en lecture seule, commit 2056a07) = 220.
        # (rayon_km/ville sur lba_recherche_entreprises, commit 3f272f6, est un
        # paramètre ajouté à un tool existant, pas un nouveau tool -- ne compte pas ici.)
        # DRIFT PRÉEXISTANT CONSTATÉ (2026-09-09, plan_1ed88719) : ce compteur
        # documentait 220 avant ce commit, mais le total RÉEL relevé (avant
        # tout ajout de cette mission) était déjà de 226 — 6 tools ajoutés
        # sans mise à jour de ce commentaire/assertion à un moment antérieur
        # non identifié. Même doctrine que le drift déjà documenté ailleurs
        # dans ce fichier (ex. test_lba_auth_required_tools.py) : signalé au
        # Chef d'Atelier plutôt qu'investigué/corrigé silencieusement ici
        # (hors scope de cette mission, coût d'investigation important pour
        # un simple compteur documentaire). Total ci-dessous = 226 (réel
        # préexistant) + lba_avoir_batch_simuler/lba_avoir_batch_creer
        # (plan_1ed88719, mode batch multi-corrections create_avoir, backend
        # bacchus_avoir_tools.py déjà en prod, gap arsenal Bacchus signalé
        # par Ivan) = 228.
        # - 1 doublon lba_devis_envoyer supprimé (t_f24a440439, bug
        # "schema != execution" — 2 définitions coexistaient dans TOOLS,
        # la stale client_code/file_base64 a été retirée) = 227.
        # + lba_piece_vente_prix_negocie_simuler/lba_piece_vente_prix_negocie_creer
        # (t_fcef8eac92, plan_b3838858, mission 4/4 — création d'une piece de
        # vente native avec prix négocié, backend
        # bacchus_piece_vente_prix_negocie_tools.py déjà en prod) = 229.
        # + lba_piece_remises_vers_fiche_simuler/appliquer (2026-09-25, brief
        # Damien — remises d'un devis/commande calées dans la fiche client).
        # Compteur resynchronisé sur la surface réelle (était déjà en retard :
        # 269 tools réels avant cet ajout, assertion figée à 229) = 271.
        # + lba_tarif_client_generer (2026-09-25) = 272.
        # + lba_document_envoyer_client_preparer/lba_document_envoyer_client = 274.
        # DRIFT PRÉ-EXISTANT (2026-10-03) : la surface réelle sur HEAD était déjà 284
        # (lba_drive_* etc., jamais comptés ici) ; 284 + lba_visites_synthese = 285 ; HEAD comptait déjà 291 (retard de 6) ; + 6 lba_promotion* = 298 ; + 4 outils Bacchus équipé (lba_dossier_catalogue, lba_dossier, lba_duckdb_schema, lba_duckdb_lire) = 302 ; + lba_entreprise_verifier, lba_page_publique_lire (vérification externe) = 304 ; + lba_mail_brouillon_creer = 305 ; + lba_fichier_lire = 306 ; + lba_parcours_detail = 307 ; + lba_clients_resume = 308 ; + lba_visite_annuler, lba_visite_supprimer = 310.
        # DRIFT PRÉ-EXISTANT (2026-11-06) : la surface réelle sur HEAD était déjà 325 (assertion figée à 310) ; 325 + lba_connaissances_metier_index/
        # lire/chercher (référentiel des connaissances métier, deux espaces interne/client, lecture seule) = 328.
        # DRIFT PRÉ-EXISTANT (2026-11-17) : HEAD comptait déjà 337 (assertion figée à 328) ; 337 + lba_tarifs_grille_initialiser_(simuler|appliquer) = 339.
        # 347 (baseline réelle mesurée 2026-11-26) + 7 tools factures dématérialisées fournisseur (lba_achats_demat_*, demande Ivan) = 354 + 2 (lba_achats_demat_pdf, _pdf_attacher) + 1 (lba_achats_reception_doublons) + 2 (lba_achats_reception_lignes_completer*) = 359.
        self.assertEqual(len(tools), 359)
        names = {t["name"] for t in tools}
        self.assertIn("lba_client_fiche", names)
        self.assertIn("lba_rep_codes", names)
        self.assertIn("lba_avoir_simuler", names)
        self.assertIn("lba_avoir_creer", names)
        self.assertIn("lba_avoir_batch_simuler", names)
        self.assertIn("lba_avoir_batch_creer", names)
        self.assertIn("lba_articles_liste", names)
        self.assertIn("lba_clients_filtre", names)
        self.assertIn("lba_achats_bl_lignes_non_imputees", names)
        self.assertIn("lba_achats_bl_resoudre_reference", names)
        self.assertIn("lba_achats_bl_importer_lignes", names)
        self.assertIn("lba_achats_bl_tracer_resolution_forcee", names)
        self.assertIn("lba_achats_bl_modifier_entete", names)
        self.assertIn("lba_achats_bl_lire_entete", names)
        self.assertIn("lba_achats_bl_deduire_taxes_calculees", names)
        self.assertIn("lba_achats_demat_rechercher", names)
        self.assertIn("lba_achats_demat_detail", names)
        self.assertIn("lba_achats_demat_proposer", names)
        self.assertIn("lba_achats_demat_creer_simuler", names)
        self.assertIn("lba_achats_demat_creer", names)
        self.assertIn("lba_achats_demat_rapprocher_simuler", names)
        self.assertIn("lba_achats_demat_rapprocher", names)
        self.assertIn("lba_achats_demat_pdf", names)
        self.assertIn("lba_achats_demat_pdf_attacher", names)

    def test_schema_prints_valid_json_schema(self):
        out = subprocess.run(
            [sys.executable, BIN_LBA, "lba_client_fiche", "--schema"],
            capture_output=True, text=True, timeout=10, check=True,
        )
        schema = json.loads(out.stdout)
        self.assertEqual(schema["type"], "object")
        self.assertIn("code", schema["required"])


class TestDirectionPropositionCreerAuthTicketExchange(unittest.TestCase):
    """Incident 2026-08-31 (synthèse Direction multi-seat, cf ledger) :
    owner_email était un champ DÉCLARATIF du payload, injecté par
    bacchus_agentic_bridge.py mais silencieusement droppé par le dispatch
    de lba_direction_proposition_creer (jamais transmis au POST). Fix
    retenu : PAS juste transmettre le champ (toujours spoofable/droppable
    sans garde serveur) — migrer ce tool vers _AUTH_REQUIRED_TOOLS, même
    ticket-exchange que lba_direction_propositions_lister. owner_email
    n'est PLUS un paramètre de ce tool : le serveur le dérive de l'identité
    authentifiée (Depends(current_user)). Verrouille que _exec transmet
    bien un header Authorization (preuve du ticket-exchange), pas un champ
    owner_email dans le payload."""

    def setUp(self):
        self._orig_post = lba_cli._post
        self._orig_mint = lba_cli._mint_cli_session_jwt

        def fake_post(path, payload, headers=None):
            raise CapturedPost(path, payload if headers is None else {**payload, "_headers": headers})

        def fake_mint(agent_id):
            return f"fake-jwt-for-{agent_id}"

        lba_cli._post = fake_post
        lba_cli._mint_cli_session_jwt = fake_mint

    def tearDown(self):
        lba_cli._post = self._orig_post
        lba_cli._mint_cli_session_jwt = self._orig_mint

    def test_owner_email_nest_plus_un_parametre_du_payload(self):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec(
                "lba_direction_proposition_creer",
                {"type": "delegation", "titre": "Relancer X", "action_proposee": "Déléguer"},
                agent_id="22fcf4a5-agent-9",
            )
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/direction/propositions")
        self.assertNotIn("owner_email", cap.payload)

    def test_declenche_le_ticket_exchange_authorization_header(self):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec(
                "lba_direction_proposition_creer",
                {"type": "delegation", "titre": "Relancer X", "action_proposee": "Déléguer"},
                agent_id="22fcf4a5-agent-9",
            )
        cap = ctx.exception
        self.assertEqual(
            cap.payload["_headers"]["Authorization"],
            "Bearer fake-jwt-for-22fcf4a5-agent-9",
        )

    def test_lba_direction_proposition_creer_dans_auth_required_tools(self):
        self.assertIn("lba_direction_proposition_creer", lba_cli._AUTH_REQUIRED_TOOLS)


class TestDirectionClassifierResponsablesCanauxEnvoisAttente(unittest.TestCase):
    """Câblage lba_direction_classifier_priorite/responsables/canaux/
    envois_attente (2026-09-06, carte t_d34e744fe6, gap remonté 2x avant ce
    sprint — bacchus_direction_tools.py exposait déjà ces 4 endpoints
    backend, zéro enregistrement CLI). classifier_priorite/responsables/
    canaux n'ont AUCUN Depends(current_user) côté backend (endpoints sans
    état personnel) — contrairement à envois_attente, seul des 4 dans
    _AUTH_REQUIRED_TOOLS (ticket-exchange, Authorization header)."""

    def setUp(self):
        self._orig_get = lba_cli._get
        self._orig_post = lba_cli._post
        self._orig_mint = lba_cli._mint_cli_session_jwt

        def fake_get(path, params, headers=None):
            raise CapturedGet(path, params if headers is None else {**params, "_headers": headers})

        def fake_post(path, payload, headers=None):
            raise CapturedPost(path, payload if headers is None else {**payload, "_headers": headers})

        def fake_mint(agent_id):
            return f"fake-jwt-for-{agent_id}"

        lba_cli._get = fake_get
        lba_cli._post = fake_post
        lba_cli._mint_cli_session_jwt = fake_mint

    def tearDown(self):
        lba_cli._get = self._orig_get
        lba_cli._post = self._orig_post
        lba_cli._mint_cli_session_jwt = self._orig_mint

    def test_classifier_priorite_posts_expected_path_and_payload(self):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_direction_classifier_priorite", {
                "priorite": "URGENT",
                "sujet": "Client X menace de résilier son contrat suite à 3 retards de livraison consécutifs",
            })
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/direction/classifier")
        self.assertEqual(cap.payload["priorite"], "URGENT")
        self.assertIsNone(cap.payload["mission_id"])
        self.assertNotIn("_headers", cap.payload)  # pas de ticket-exchange pour ce tool

    def test_classifier_priorite_transmits_mission_id_when_present(self):
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_direction_classifier_priorite", {
                "priorite": "A_TRAITER", "sujet": "x" * 45, "mission_id": "mr_abc123",
            })
        self.assertEqual(ctx.exception.payload["mission_id"], "mr_abc123")

    def test_classifier_priorite_requires_priorite_and_sujet(self):
        with self.assertRaises(lba_cli.LbaCliError):
            lba_cli._exec("lba_direction_classifier_priorite", {"sujet": "x" * 45})
        with self.assertRaises(lba_cli.LbaCliError):
            lba_cli._exec("lba_direction_classifier_priorite", {"priorite": "URGENT"})

    def test_classifier_priorite_not_in_auth_required_tools(self):
        self.assertNotIn("lba_direction_classifier_priorite", lba_cli._AUTH_REQUIRED_TOOLS)

    def test_responsables_gets_expected_path_without_texte(self):
        with self.assertRaises(CapturedGet) as ctx:
            lba_cli._exec("lba_direction_responsables", {})
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/direction/responsables")
        self.assertIsNone(cap.params["texte"])
        self.assertNotIn("_headers", cap.params)

    def test_responsables_transmits_texte_when_present(self):
        with self.assertRaises(CapturedGet) as ctx:
            lba_cli._exec("lba_direction_responsables", {"texte": "retard livraison chauffeur"})
        self.assertEqual(ctx.exception.params["texte"], "retard livraison chauffeur")

    def test_responsables_not_in_auth_required_tools(self):
        self.assertNotIn("lba_direction_responsables", lba_cli._AUTH_REQUIRED_TOOLS)

    def test_canaux_gets_expected_path_and_params(self):
        with self.assertRaises(CapturedGet) as ctx:
            lba_cli._exec("lba_direction_canaux", {"responsable_id": "sav", "priorite": "URGENT"})
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/direction/canaux")
        self.assertEqual(cap.params["responsable_id"], "sav")
        self.assertEqual(cap.params["priorite"], "URGENT")
        self.assertNotIn("_headers", cap.params)

    def test_canaux_requires_responsable_id(self):
        with self.assertRaises(lba_cli.LbaCliError):
            lba_cli._exec("lba_direction_canaux", {"priorite": "URGENT"})

    def test_canaux_not_in_auth_required_tools(self):
        self.assertNotIn("lba_direction_canaux", lba_cli._AUTH_REQUIRED_TOOLS)

    def test_envois_attente_gets_expected_path_with_auth_header(self):
        with self.assertRaises(CapturedGet) as ctx:
            lba_cli._exec("lba_direction_envois_attente", {}, agent_id="22fcf4a5-agent-9")
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/direction/envois-attente")
        self.assertEqual(cap.params["_headers"]["Authorization"], "Bearer fake-jwt-for-22fcf4a5-agent-9")

    def test_envois_attente_dans_auth_required_tools(self):
        self.assertIn("lba_direction_envois_attente", lba_cli._AUTH_REQUIRED_TOOLS)

    def test_all_4_tools_registered_in_tools_list(self):
        names = {t["name"] for t in lba_cli.TOOLS}
        for name in ("lba_direction_classifier_priorite", "lba_direction_responsables",
                     "lba_direction_canaux", "lba_direction_envois_attente"):
            self.assertIn(name, names)


class TestCapacitesRechercher(unittest.TestCase):
    """lba_capacites_rechercher (2026-09-06, ordre Damien) — auto-connaissance
    de l'arsenal, réflexe anti-"non je ne peux pas" répondu depuis la mémoire
    du modèle plutôt que depuis le catalogue réel. Zéro réseau : appelle _exec
    directement, aucun mock HTTP requis."""

    def test_returns_json_with_expected_shape(self):
        raw = lba_cli._exec("lba_capacites_rechercher", {"query": "envoyer un devis"})
        data = json.loads(raw)
        self.assertIn("matches", data)
        self.assertIn("total_tools_disponibles", data)
        self.assertGreater(data["total_tools_disponibles"], 0)

    def test_finds_devis_envoyer_for_devis_query(self):
        raw = lba_cli._exec("lba_capacites_rechercher", {"query": "envoyer un devis par mail"})
        names = {m["name"] for m in json.loads(raw)["matches"]}
        self.assertIn("lba_devis_envoyer", names)

    def test_negation_prefix_bridges_activation_desactivation(self):
        # "désactiver" doit matcher un tool dont la description parle
        # d'"activer"/"désactive" (isActif) — cf _stems, antonyme par préfixe.
        raw = lba_cli._exec("lba_capacites_rechercher", {"query": "desactiver un client", "limit": 10})
        names = {m["name"] for m in json.loads(raw)["matches"]}
        self.assertIn("lba_prospect_activation", names)

    def test_excludes_itself_from_results(self):
        raw = lba_cli._exec("lba_capacites_rechercher", {"query": "rechercher un tool capacite"})
        names = {m["name"] for m in json.loads(raw)["matches"]}
        self.assertNotIn("lba_capacites_rechercher", names)

    def test_empty_query_token_returns_empty_matches_not_crash(self):
        raw = lba_cli._exec("lba_capacites_rechercher", {"query": "ok"})
        data = json.loads(raw)
        self.assertEqual(data["matches"], [])

    def test_no_confirmation_or_auth_required(self):
        # Tool de lecture pure locale — ni _CONFIRMATION_REQUIRED_TOOLS ni
        # _AUTH_REQUIRED_TOOLS, sinon Bacchus hésiterait a l'appeler par reflexe.
        self.assertNotIn("lba_capacites_rechercher", lba_cli._CONFIRMATION_REQUIRED_TOOLS)
        self.assertNotIn("lba_capacites_rechercher", lba_cli._AUTH_REQUIRED_TOOLS)

    def test_registered_in_tools_list(self):
        names = {t["name"] for t in lba_cli.TOOLS}
        self.assertIn("lba_capacites_rechercher", names)


class TestAchatsBlImporterLignesSousLignes(unittest.TestCase):
    """Mission #4 (plan_aaa13ea2) : extension du schema JSON lba_achats_bl_
    importer_lignes pour exposer sous_lignes (facturation d'une même ligne
    BL en plusieurs portions prix/remise différents — cas gratuités
    fournisseur). Verrouille le schema exposé côté Bacchus + le passthrough
    intégral au dispatch (aucune transformation attendue, le dispatcher
    forwarde lignes_facturees tel quel vers prisma-api)."""

    def setUp(self):
        self._orig_post = lba_cli._post

        def fake_post(path, payload, headers=None):
            raise CapturedPost(path, payload)

        lba_cli._post = fake_post

    def tearDown(self):
        lba_cli._post = self._orig_post

    def _schema(self):
        tool = next(t for t in lba_cli.TOOLS if t["name"] == "lba_achats_bl_importer_lignes")
        return tool["inputSchema"]["properties"]["lignes_facturees"]["items"]["properties"]

    def test_schema_exposes_sous_lignes_field(self):
        props = self._schema()
        self.assertIn("sous_lignes", props)
        sl_items = props["sous_lignes"]["items"]
        self.assertEqual(sl_items["required"], ["quantite_facturee", "prix_unitaire_facture"])
        self.assertIn("remise1_pct", sl_items["properties"])

    def test_sous_lignes_passthrough_unchanged(self):
        sous_lignes = [
            {"quantite_facturee": 7, "prix_unitaire_facture": 0.7395},
            {"quantite_facturee": 3, "prix_unitaire_facture": 0.7395, "remise1_pct": 100},
        ]
        lignes_facturees = [{"id_ligne": 52924, "quantite_facturee": 10, "sous_lignes": sous_lignes}]
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_achats_bl_importer_lignes", {
                "ids_lignes": [52924], "lignes_facturees": lignes_facturees,
                "confirm": True, "agent_id": "22fcf4a5-agent-1",
            })
        cap = ctx.exception
        self.assertEqual(cap.path, "/api/bacchus/achats/facturation/importer-lignes")
        self.assertEqual(cap.payload["lignes_facturees"], lignes_facturees)
        self.assertEqual(cap.payload["lignes_facturees"][0]["sous_lignes"], sous_lignes)

    def test_lignes_facturees_without_sous_lignes_still_optional(self):
        # non-régression : sous_lignes absent doit rester un cas valide,
        # comportement inchangé (une seule quantite/prix par id_ligne).
        lignes_facturees = [{"id_ligne": 52924, "quantite_facturee": 10, "prix_unitaire_facture": 0.7395}]
        with self.assertRaises(CapturedPost) as ctx:
            lba_cli._exec("lba_achats_bl_importer_lignes", {
                "ids_lignes": [52924], "lignes_facturees": lignes_facturees,
                "confirm": True, "agent_id": "22fcf4a5-agent-1",
            })
        cap = ctx.exception
        self.assertEqual(cap.payload["lignes_facturees"], lignes_facturees)
        self.assertNotIn("sous_lignes", cap.payload["lignes_facturees"][0])


class TestVisitesSynthese(unittest.TestCase):
    """lba_visites_synthese : 4 piliers en parallèle, même fenêtre, échec isolé."""

    def setUp(self):
        self._orig_get = lba_cli._get
        self.calls = []

    def tearDown(self):
        lba_cli._get = self._orig_get

    def _install(self, failing=None):
        def fake_get(path, params, headers=None, timeout=30):
            self.calls.append((path, params))
            if failing and failing in path:
                raise lba_cli.LbaCliError("HTTP 500")
            return json.dumps({"path": path})
        lba_cli._get = fake_get

    def test_defaults_30_days_and_short_limit_on_all_pillars(self):
        self._install()
        out = json.loads(lba_cli._exec("lba_visites_synthese", {}))
        self.assertEqual(len(self.calls), 4)
        by_path = dict(self.calls)
        for path in ("/api/me/evenements/kpis", "/api/me/evenements/qualite-ciblage",
                     "/api/me/evenements/value-key"):
            self.assertEqual(by_path[path]["days_back"], 30)
        self.assertEqual(by_path["/api/me/clients-gagnes-perdus"]["limit"], 10)
        self.assertEqual(out["erreurs"], {})
        self.assertEqual(out["periode"], {"days_back": 30})
        for k in ("couverture", "ciblage", "valeur_creee", "conquete"):
            self.assertIsNotNone(out[k])

    def test_top_non_visites_forwarded_to_ciblage_only(self):
        self._install()
        lba_cli._exec("lba_visites_synthese", {"top_non_visites": 3})
        by_path = dict(self.calls)
        self.assertEqual(by_path["/api/me/evenements/qualite-ciblage"]["top_non_visites"], 3)
        self.assertNotIn("top_non_visites", by_path["/api/me/evenements/kpis"])

    def test_explicit_args_are_forwarded(self):
        self._install()
        lba_cli._exec("lba_visites_synthese", {"days_back": 90, "rep_code": "X", "limit": 5})
        by_path = dict(self.calls)
        self.assertEqual(by_path["/api/me/evenements/kpis"]["days_back"], 90)
        self.assertEqual(by_path["/api/me/evenements/kpis"]["rep_code"], "X")
        self.assertEqual(by_path["/api/me/clients-gagnes-perdus"]["limit"], 5)

    def test_one_pillar_failure_does_not_block_others(self):
        self._install(failing="value-key")
        out = json.loads(lba_cli._exec("lba_visites_synthese", {}))
        self.assertIsNone(out["valeur_creee"])
        self.assertIn("valeur_creee", out["erreurs"])
        self.assertIsNotNone(out["couverture"])
        self.assertIsNotNone(out["conquete"])


if __name__ == "__main__":
    unittest.main()
