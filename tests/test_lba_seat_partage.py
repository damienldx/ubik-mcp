#!/usr/bin/env python3
"""SEAT PARTAGÉ (2026-12-04, demande Damien : l'assistante d'André partage le Bacchus d'André) — bin/lba choisit
l'identité Microsoft / « Mes documents » de l'appel parmi les titulaires du seat.

Priorité : --as > env LBA_AS_EMAIL > interlocuteur du tour ($HOME/.bacchus_interlocuteur, posé par le chat Bacchus) >
rien (= titulaire principal côté backend). L'identité demandée est COUVERTE par la preuve HMAC ; un JWT en cache n'est
jamais servi à une autre identité. HERMÉTIQUE : HOME, secret et réseau sont substitués."""
from __future__ import annotations

import hmac
import json
import os
import time
import types
import uuid
from hashlib import sha256

import pytest

_HERE = os.path.dirname(os.path.realpath(__file__))
_BIN_LBA = os.path.join(_HERE, "..", "bin", "lba")
SEAT = "22fcf4a5-agent-1"
DIRECTION = "direction@lba-boissons.com"
ASSISTANTE = "assistante@lba-boissons.fr"


def _load_lba():
    mod = types.ModuleType("bin_lba_seat")
    mod.__file__ = os.path.realpath(_BIN_LBA)
    with open(_BIN_LBA) as f:
        exec(compile(f.read(), _BIN_LBA, "exec"), mod.__dict__)
    return mod


@pytest.fixture
def lba(tmp_path, monkeypatch):
    mod = _load_lba()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LBA_AS_EMAIL", raising=False)
    uid = f"test-{uuid.uuid4().hex}"  # UN identifiant par test : cache JWT isolé mais retrouvable d'un appel à l'autre
    monkeypatch.setattr(os, "getuid", lambda: uid)
    secret = tmp_path / "cli-session.secret"
    secret.write_bytes(b"s3cret-de-test")
    monkeypatch.setattr(mod, "_CLI_SESSION_SECRET_PATH", str(secret))
    return mod


def _poser_interlocuteur(tmp_path, email, *, agent_id=SEAT, age_s=0):
    (tmp_path / ".bacchus_interlocuteur").write_text(json.dumps({"email": email, "agent_id": agent_id, "ts": time.time() - age_s}))


# ── priorité de l'identité ──────────────────────────────────────────────────────────────────────────────

def test_sans_rien_pas_d_identite_demandee(lba):
    assert lba._resolve_as_email() is None


def test_l_interlocuteur_du_tour_est_lu_dans_le_home_du_seat(lba, tmp_path):
    _poser_interlocuteur(tmp_path, "Assistante@LBA-boissons.fr")
    assert lba._resolve_as_email(SEAT) == ASSISTANTE


def test_l_env_prime_sur_le_fichier_et_l_option_prime_sur_l_env(lba, tmp_path, monkeypatch):
    _poser_interlocuteur(tmp_path, ASSISTANTE)
    monkeypatch.setenv("LBA_AS_EMAIL", DIRECTION)
    assert lba._resolve_as_email() == DIRECTION
    lba._AS_EMAIL = "Assistante@lba-boissons.fr"
    assert lba._resolve_as_email() == ASSISTANTE


def test_fichier_illisible_ou_vide_retombe_sur_le_defaut(lba, tmp_path):
    (tmp_path / ".bacchus_interlocuteur").write_text("{pas du json")
    assert lba._resolve_as_email() is None
    (tmp_path / ".bacchus_interlocuteur").write_text(json.dumps({"email": "  "}))
    assert lba._resolve_as_email() is None


# ── preuve HMAC et corps de l'échange ───────────────────────────────────────────────────────────────────

class _Rep:
    def __init__(self, corps):
        self._c = corps

    def read(self):
        return json.dumps(self._c).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def echange(lba, monkeypatch):
    envois = []

    def _urlopen(req, timeout=0):
        envois.append(json.loads(req.data.decode()))
        return _Rep({"jwt": f"jwt-{len(envois)}"})
    monkeypatch.setattr(lba.urllib.request, "urlopen", _urlopen)
    return envois


def _hmac(secret, message):
    return hmac.new(secret, message.encode(), sha256).hexdigest()


def test_sans_identite_le_format_historique_est_inchange(lba, echange):
    lba._mint_cli_session_jwt(SEAT)
    corps = echange[0]
    assert "as_email" not in corps  # les anciens backends ne voient rien de nouveau
    assert corps["proof"] == _hmac(b"s3cret-de-test", f"{SEAT}:{corps['expiry']}")


def test_avec_identite_elle_est_envoyee_et_signee(lba, echange):
    lba._mint_cli_session_jwt(SEAT, ASSISTANTE)
    corps = echange[0]
    assert corps["as_email"] == ASSISTANTE
    assert corps["proof"] == _hmac(b"s3cret-de-test", f"{SEAT}:{corps['expiry']}:{ASSISTANTE}")
    assert corps["proof"] != _hmac(b"s3cret-de-test", f"{SEAT}:{corps['expiry']}")  # pas la preuve du format historique


# ── cache : un JWT par identité ─────────────────────────────────────────────────────────────────────────

def test_le_cache_ne_sert_jamais_le_jwt_d_une_autre_identite(lba, tmp_path, echange):
    assert lba._cached_session_jwt(SEAT) == "jwt-1"            # titulaire principal
    _poser_interlocuteur(tmp_path, ASSISTANTE)
    assert lba._cached_session_jwt(SEAT) == "jwt-2"            # l'assistante : NOUVEL échange, pas le jwt de direction@
    assert echange[1]["as_email"] == ASSISTANTE and "as_email" not in echange[0]
    assert lba._cached_session_jwt(SEAT) == "jwt-2"            # puis son propre cache
    _poser_interlocuteur(tmp_path, DIRECTION)
    assert lba._cached_session_jwt(SEAT) == "jwt-3"            # retour à André : encore un échange pour SON identité
    assert len(echange) == 3


def test_chemins_de_cache_distincts_par_identite(lba):
    chemins = {lba._jwt_cache_path(SEAT), lba._jwt_cache_path(SEAT, ASSISTANTE), lba._jwt_cache_path(SEAT, DIRECTION)}
    assert len(chemins) == 3


# ── Revue Leonard (t_2dd57a7a61) : fichier périmé (P2-3), neutre, ou d'un autre seat (P3-2) ─────────────────

def test_un_fichier_perime_est_ignore_p2_3(lba, tmp_path):
    _poser_interlocuteur(tmp_path, ASSISTANTE, age_s=lba._INTERLOCUTEUR_MAX_AGE_SEC - 5)
    assert lba._resolve_as_email(SEAT) == ASSISTANTE  # encore dans la fenêtre d'un tour
    _poser_interlocuteur(tmp_path, ASSISTANTE, age_s=lba._INTERLOCUTEUR_MAX_AGE_SEC + 5)
    assert lba._resolve_as_email(SEAT) is None  # trop vieux : titulaire principal, jamais « le dernier interlocuteur »
    _poser_interlocuteur(tmp_path, ASSISTANTE, age_s=30 * 24 * 3600)
    assert lba._resolve_as_email(SEAT) is None


def test_un_fichier_sans_ts_est_ignore(lba, tmp_path):
    (tmp_path / ".bacchus_interlocuteur").write_text(json.dumps({"email": ASSISTANTE, "agent_id": SEAT}))
    assert lba._resolve_as_email(SEAT) is None


def test_un_fichier_neutre_ne_donne_aucune_identite_p2_2b(lba, tmp_path):
    (tmp_path / ".bacchus_interlocuteur").write_text(json.dumps({"email": None, "agent_id": SEAT, "ts": time.time()}))
    assert lba._resolve_as_email(SEAT) is None


def test_le_fichier_d_un_seat_n_est_pas_envoye_pour_un_autre_seat_p3_2(lba, tmp_path):
    _poser_interlocuteur(tmp_path, ASSISTANTE, agent_id=SEAT)
    assert lba._resolve_as_email("22fcf4a5-agent-10") is None  # --agent-id d'un autre seat : pas d'identité empruntée
    assert lba._resolve_as_email("e05fb8e3-agent-1") is None
    assert lba._resolve_as_email(SEAT) == ASSISTANTE


def test_l_option_explicite_reste_prioritaire_meme_sur_un_autre_seat(lba, tmp_path):
    _poser_interlocuteur(tmp_path, ASSISTANTE, agent_id=SEAT)
    lba._AS_EMAIL = DIRECTION
    assert lba._resolve_as_email("22fcf4a5-agent-10") == DIRECTION  # voulu : le backend arbitre (403 hors titulaires)
