#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
GESTION PÉDAGOGIQUE WEB : semestres, UE, matières, moyennes, crédits, délibérations
Version MULTI-UTILISATEURS (plusieurs personnes en même temps)
=============================================================================
Lancement :   python gestion_pedagogique_web.py            (port 8000)
              python gestion_pedagogique_web.py 9000       (autre port)
Puis ouvrir   http://localhost:8000
Les autres utilisateurs du même réseau (Wi-Fi, salle) ouvrent l'adresse
« Réseau » affichée au démarrage, par exemple http://192.168.1.20:8000

AUCUNE INSTALLATION : uniquement la bibliothèque standard de Python 3.9+.

COMMENT PLUSIEURS PERSONNES TRAVAILLENT EN MÊME TEMPS SANS SE BLOQUER
---------------------------------------------------------------------
 1. Un seul serveur détient les données (base SQLite en mode WAL) ; chaque
    utilisateur n'a besoin que d'un navigateur.
 2. Une note = UNE cellule = UNE écriture indépendante. Deux personnes qui
    saisissent des notes différentes ne se gênent jamais.
 3. Les écritures sont de courtes transactions (quelques millisecondes) :
    SQLite les met en file d'attente, personne n'attend visiblement.
 4. Les lectures ne bloquent jamais les écritures (mode WAL).
 5. Mise à jour EN DIRECT : chaque navigateur interroge le serveur toutes les
    1,5 s ; si quelqu'un a modifié quelque chose, l'écran se met à jour tout
    seul (la case que vous êtes en train de taper n'est jamais écrasée).
 6. Chaque note garde le nom de la dernière personne qui l'a modifiée, et la
    liste des utilisateurs connectés est affichée en haut.

STRUCTURE PÉDAGOGIQUE (système LMD)
-----------------------------------
  Classe  ->  Semestres (S1, S2)  ->  UE (unités d'enseignement)  ->  Matières
  - Une UE appartient à un semestre ; une matière appartient à une UE
    (ou directement à un semestre).
  - Moyenne d'une matière = Devoir 30 % + TP 20 % + Examen 50 %.
  - Moyenne d'une UE = moyenne des matières de l'UE pondérée par les coefficients.
  - Moyenne d'un semestre = somme(moyenne matière x coef) / somme(coef).
  - Moyenne annuelle = moyenne des semestres pondérée par leurs crédits.
  CRÉDITS
  - Matière validée (moyenne >= 10) -> ses crédits sont acquis.
  - UE validée (moyenne d'UE >= 10) -> TOUS les crédits de l'UE sont acquis
    (compensation entre matières d'une même UE).
  - Semestre : étudiant « Admis » (moyenne >= 10) -> tous les crédits du semestre.
  - Année : moyenne annuelle >= 10 -> tous les crédits de l'année (compensation
    entre semestres).
  Les seuils et règles sont modifiables dans les constantes ci-dessous.
"""
from __future__ import annotations

import csv
import io
import json
import os
import random
import socket
import sqlite3
import sys
import threading
import time
import traceback
import webbrowser
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

# ============================================================================
# 1. PARAMÈTRES PÉDAGOGIQUES
# ============================================================================
POIDS_NOTES = {"devoir": 0.30, "tp": 0.20, "examen": 0.50}
LIBELLES_NOTES = {"devoir": "Devoir", "tp": "TP", "examen": "Examen"}
SEUIL_ADMIS = 10.0
SEUIL_RATTRAPAGE = 8.0
SEUIL_VALIDATION = 10.0        # validation d'une matière ou d'une UE
COMPENSATION = True            # un Admis valide tous les crédits (semestre / année)
ADMIS, RATTRAPAGE, AJOURNE, INCOMPLET = "Admis", "Rattrapage", "Ajourné", "Incomplet"
VERSION_APP = "v3.1 - classes stockees, ouvertes a la demande"
ANNEE = "ANNEE"                # code spécial : bilan annuel
# La base est enregistrée À CÔTÉ de ce fichier : où que vous lanciez Python, vous retrouvez
# toujours les mêmes classes. (On peut imposer un autre emplacement avec la variable GP_DB.)
DB_PATH = os.environ.get("GP_DB") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "gestion_pedagogique.db")

assert abs(sum(POIDS_NOTES.values()) - 1.0) < 1e-9


# ============================================================================
# 2. OUTILS
# ============================================================================
def fmt(v, d=2) -> str:
    return "" if v is None else f"{v:.{d}f}".replace(".", ",")


def fmt_auto(v) -> str:
    return "" if v is None else fmt(v, 0 if float(v).is_integer() else 2)


def lire_note(v):
    """« 12,5 » -> 12.5 ; vide -> None ; erreur si hors de 0 à 20."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        x = float(v)
    else:
        t = str(v).strip().replace(",", ".")
        if t == "":
            return None
        try:
            x = float(t)
        except ValueError:
            raise ValueError(f"« {v} » n'est pas un nombre valide.")
    if not 0 <= x <= 20:
        raise ValueError("La note doit être comprise entre 0 et 20.")
    return x


def lire_nombre(v, nom, defaut=None):
    t = str(v if v is not None else "").strip().replace(",", ".")
    if t == "":
        if defaut is None:
            raise ValueError(f"{nom} : valeur obligatoire.")
        return defaut
    try:
        x = float(t)
    except ValueError:
        raise ValueError(f"{nom} doit être un nombre.")
    if x != x:
        raise ValueError(f"{nom} doit être un nombre.")
    return x


# ============================================================================
# 3. CLASSES MÉTIER
# ============================================================================
class Etudiant:
    def __init__(self, matricule, nom, prenom, classe):
        matricule, nom, prenom, classe = (str(s).strip() for s in (matricule, nom, prenom, classe))
        if not (matricule and nom and prenom and classe):
            raise ValueError("Matricule, nom, prénom et classe sont obligatoires.")
        self.matricule, self.nom = matricule.upper(), nom.upper()
        self.prenom, self.classe = prenom.title(), classe

    @property
    def nom_complet(self):
        return f"{self.prenom} {self.nom}"


class Semestre:
    def __init__(self, code, intitule=""):
        code = str(code).strip().upper()
        if not code:
            raise ValueError("Le code du semestre est obligatoire.")
        self.code, self.intitule = code, (str(intitule).strip() or f"Semestre {code}")


class UE:
    """Unité d'enseignement : regroupe des matières d'un même semestre."""

    def __init__(self, code, intitule, semestre):
        code, intitule = str(code).strip().upper(), str(intitule).strip()
        if not code or not intitule:
            raise ValueError("Le code et l'intitulé de l'UE sont obligatoires.")
        if not str(semestre).strip():
            raise ValueError("Choisissez le semestre de l'UE.")
        self.code, self.intitule, self.semestre = code, intitule, str(semestre).strip().upper()


class Matiere:
    def __init__(self, code, intitule, coefficient, credits=None, ue="", semestre="S1"):
        code, intitule = str(code).strip(), str(intitule).strip()
        if not code or not intitule:
            raise ValueError("Le code et l'intitulé sont obligatoires.")
        if coefficient <= 0:
            raise ValueError("Le coefficient doit être strictement positif.")
        credits = coefficient if credits is None else credits
        if credits < 0:
            raise ValueError("Les crédits ne peuvent pas être négatifs.")
        self.code, self.intitule = code.upper(), intitule
        self.coefficient, self.credits = float(coefficient), float(credits)
        self.ue, self.semestre = str(ue or "").strip().upper(), str(semestre or "").strip().upper()


class Note:
    TYPES = ("devoir", "tp", "examen")

    def __init__(self, devoir=None, tp=None, examen=None):
        self.devoir, self.tp, self.examen = devoir, tp, examen

    def moyenne(self):
        total = poids = 0.0
        for t in self.TYPES:
            v = getattr(self, t)
            if v is not None:
                total += v * POIDS_NOTES[t]
                poids += POIDS_NOTES[t]
        return total / poids if poids else None


class Classe:
    """Étudiants + semestres + UE + matières + notes d'une classe."""

    def __init__(self, nom):
        self.nom = nom
        self.etudiants: dict[str, Etudiant] = {}
        self.semestres: list[Semestre] = []
        self.ues: list[UE] = []
        self.matieres: list[Matiere] = []
        self.notes: dict[tuple[str, str], Note] = {}

    # ---- sélections -------------------------------------------------------
    def matieres_de(self, semestre=None):
        """Matières d'un semestre (ou toutes si semestre est None / ANNEE)."""
        if not semestre or semestre == ANNEE:
            return list(self.matieres)
        return [m for m in self.matieres if m.semestre == semestre]

    def ues_de(self, semestre=None):
        if not semestre or semestre == ANNEE:
            return list(self.ues)
        return [u for u in self.ues if u.semestre == semestre]

    def matieres_ue(self, code_ue):
        return [m for m in self.matieres if m.ue == code_ue]

    def credits_ue(self, code_ue):
        return sum(m.credits for m in self.matieres_ue(code_ue))

    def total_credits(self, semestre=None):
        return sum(m.credits for m in self.matieres_de(semestre))

    # ---- calculs ----------------------------------------------------------
    def get_note(self, mat, code):
        return self.notes.get((mat, code))

    def moyenne_matiere(self, mat, code):
        n = self.get_note(mat, code)
        return n.moyenne() if n else None

    def moyenne_ponderee(self, mat, matieres):
        """Moyenne pondérée par coefficients ; None si une matière n'a aucune note."""
        if not matieres:
            return None
        total = coef = 0.0
        for m in matieres:
            moy = self.moyenne_matiere(mat, m.code)
            if moy is None:
                return None
            total += moy * m.coefficient
            coef += m.coefficient
        return round(total / coef, 2)

    def moyenne_ue(self, mat, code_ue):
        return self.moyenne_ponderee(mat, self.matieres_ue(code_ue))

    def moyenne_semestre(self, mat, semestre):
        return self.moyenne_ponderee(mat, self.matieres_de(semestre))

    def matiere_validee(self, mat, code):
        moy = self.moyenne_matiere(mat, code)
        return moy is not None and round(moy, 2) >= SEUIL_VALIDATION

    def ue_validee(self, mat, code_ue):
        moy = self.moyenne_ue(mat, code_ue)
        return moy is not None and moy >= SEUIL_VALIDATION

    def matiere_acquise(self, mat, m):
        """Crédits de la matière acquis ? (matière validée OU UE validée)"""
        return self.matiere_validee(mat, m.code) or (bool(m.ue) and self.ue_validee(mat, m.ue))

    def credits_valides(self, mat, semestre=None):
        return sum(m.credits for m in self.matieres_de(semestre) if self.matiere_acquise(mat, m))


@dataclass
class Resultat:
    etudiant: Etudiant
    moyennes: dict
    moyenne: float | None
    rang: int | None
    decision: str
    manquantes: list = field(default_factory=list)
    credits: float = 0.0
    compense: bool = False
    ue_moyennes: dict = field(default_factory=dict)
    ue_validees: list = field(default_factory=list)
    moy_semestres: dict = field(default_factory=dict)


class Deliberation:
    """Calculs d'un SEMESTRE (semestre='S1') ou du BILAN ANNUEL (semestre=ANNEE)."""

    def __init__(self, classe: Classe, semestre=None, seuil_admis=SEUIL_ADMIS,
                 seuil_rattrapage=SEUIL_RATTRAPAGE, compensation=COMPENSATION):
        self.classe = classe
        self.semestre = semestre or ANNEE
        self.seuil_admis, self.seuil_rattrapage = seuil_admis, seuil_rattrapage
        self.compensation = compensation
        self.resultats: list[Resultat] = []
        self.subs: list[Deliberation] = []
        self.calculer()

    # ---- libellés ---------------------------------------------------------
    @property
    def titre(self):
        if self.semestre == ANNEE:
            return "BILAN ANNUEL"
        s = next((x for x in self.classe.semestres if x.code == self.semestre), None)
        return f"SEMESTRE {self.semestre}" + (f" - {s.intitule}" if s else "")

    def decision(self, moyenne):
        if moyenne is None:
            return INCOMPLET
        if moyenne >= self.seuil_admis:
            return ADMIS
        if moyenne >= self.seuil_rattrapage:
            return RATTRAPAGE
        return AJOURNE

    # ---- calcul principal -------------------------------------------------
    def calculer(self):
        if self.semestre == ANNEE:
            self._calculer_annee()
        else:
            self._calculer_semestre()
        return self.resultats

    def _calculer_semestre(self):
        c, s = self.classe, self.semestre
        self.subs = [self]
        ms, total = c.matieres_de(s), c.total_credits(s)
        liste = []
        for e in c.etudiants.values():
            moyennes = {m.code: c.moyenne_matiere(e.matricule, m.code) for m in ms}
            manquantes = [k for k, v in moyennes.items() if v is None]
            moy = c.moyenne_ponderee(e.matricule, ms)
            dec = self.decision(moy)
            credits, comp = c.credits_valides(e.matricule, s), False
            if self.compensation and dec == ADMIS and credits < total:
                credits, comp = total, True
            ue_m = {u.code: c.moyenne_ue(e.matricule, u.code) for u in c.ues_de(s)}
            ue_v = [u.code for u in c.ues_de(s) if c.ue_validee(e.matricule, u.code)]
            liste.append(Resultat(e, moyennes, moy, None, dec, manquantes, credits, comp, ue_m, ue_v,
                                  {s: moy}))
        self._classer(liste)

    def _calculer_annee(self):
        c = self.classe
        self.subs = [Deliberation(c, s.code, self.seuil_admis, self.seuil_rattrapage, self.compensation)
                     for s in c.semestres if c.matieres_de(s.code)]
        total = c.total_credits()
        liste = []
        for e in c.etudiants.values():
            rs = [next(r for r in sub.resultats if r.etudiant.matricule == e.matricule) for sub in self.subs]
            moyennes, ue_m, ue_v, manq, moy_sem = {}, {}, [], [], {}
            for sub, r in zip(self.subs, rs):
                moyennes.update(r.moyennes)
                ue_m.update(r.ue_moyennes)
                ue_v += r.ue_validees
                manq += r.manquantes
                moy_sem[sub.semestre] = r.moyenne
            if not rs or any(r.moyenne is None for r in rs):
                moy = None
            else:
                poids = [sub.total_credits() or 1 for sub in self.subs]
                moy = round(sum(r.moyenne * p for r, p in zip(rs, poids)) / sum(poids), 2)
            dec = self.decision(moy)
            credits, comp = sum(r.credits for r in rs), any(r.compense for r in rs)
            if self.compensation and dec == ADMIS and credits < total:
                credits, comp = total, True
            liste.append(Resultat(e, moyennes, moy, None, dec, manq, credits, comp, ue_m, ue_v, moy_sem))
        self._classer(liste)

    def _classer(self, liste):
        evalues = sorted((r for r in liste if r.moyenne is not None),
                         key=lambda r: (-r.moyenne, r.etudiant.nom, r.etudiant.prenom))
        prec, rang_prec = None, 0
        for pos, r in enumerate(evalues, start=1):
            if r.moyenne == prec:
                r.rang = rang_prec
            else:
                r.rang = rang_prec = pos
                prec = r.moyenne
        inc = sorted((r for r in liste if r.moyenne is None), key=lambda r: (r.etudiant.nom, r.etudiant.prenom))
        self.resultats = evalues + inc

    # ---- statistiques -----------------------------------------------------
    @property
    def evalues(self):
        return [r for r in self.resultats if r.moyenne is not None]

    def effectifs(self):
        return Counter(r.decision for r in self.resultats)

    def taux_reussite(self):
        ev = self.evalues
        return 100.0 * sum(1 for r in ev if r.decision == ADMIS) / len(ev) if ev else 0.0

    def moyenne_classe(self):
        ev = self.evalues
        return sum(r.moyenne for r in ev) / len(ev) if ev else None

    def premier(self):
        return self.evalues[0] if self.evalues else None

    def dernier(self):
        return self.evalues[-1] if self.evalues else None

    def total_credits(self):
        return self.classe.total_credits(self.semestre)

    def nb_valide(self):
        t = self.total_credits()
        return sum(1 for r in self.evalues if t > 0 and r.credits >= t)

    def credits_moyens(self):
        ev = self.evalues
        return sum(r.credits for r in ev) / len(ev) if ev else None

    def stats_ue(self):
        out = []
        for u in self.classe.ues_de(self.semestre):
            evalues = [r for r in self.resultats if r.ue_moyennes.get(u.code) is not None]
            out.append({"code": u.code, "intitule": u.intitule, "semestre": u.semestre,
                        "credits": self.classe.credits_ue(u.code), "evalues": len(evalues),
                        "validees": sum(1 for r in evalues if u.code in r.ue_validees)})
        return out

    # ---- relevé de notes --------------------------------------------------
    def releve(self, matricule):
        c = self.classe
        res = next((r for r in self.resultats if r.etudiant.matricule == matricule), None)
        if not res:
            raise ValueError("Étudiant introuvable.")

        def ligne(m):
            n = c.get_note(matricule, m.code)
            moy = n.moyenne() if n else None
            acquis = None if moy is None else (m.credits if c.matiere_acquise(matricule, m) else 0.0)
            return {"code": m.code, "intitule": m.intitule, "coef": m.coefficient, "credits": m.credits,
                    "devoir": getattr(n, "devoir", None), "tp": getattr(n, "tp", None),
                    "examen": getattr(n, "examen", None), "moyenne": moy,
                    "points": None if moy is None else moy * m.coefficient, "acquis": acquis}

        semestres = []
        for sub in self.subs:
            r = next(x for x in sub.resultats if x.etudiant.matricule == matricule)
            s = sub.semestre
            groupes = []
            for u in c.ues_de(s):
                groupes.append({"code": u.code, "intitule": u.intitule,
                                "moyenne": r.ue_moyennes.get(u.code), "validee": u.code in r.ue_validees,
                                "credits": c.credits_ue(u.code),
                                "lignes": [ligne(m) for m in c.matieres_ue(u.code) if m.semestre == s]})
            hors = [m for m in c.matieres_de(s) if not any(u.code == m.ue for u in c.ues_de(s))]
            if hors:
                groupes.append({"code": "", "intitule": "Hors UE", "moyenne": None, "validee": False,
                                "credits": sum(m.credits for m in hors), "lignes": [ligne(m) for m in hors]})
            semestres.append({"code": s, "titre": sub.titre, "moyenne": r.moyenne, "rang": r.rang,
                              "nb": len(sub.evalues), "decision": r.decision, "credits": r.credits,
                              "total_credits": sub.total_credits(), "compense": r.compense,
                              "groupes": groupes})
        e = res.etudiant
        return {"matricule": e.matricule, "nom_complet": e.nom_complet, "classe": e.classe,
                "titre": self.titre, "annuel": self.semestre == ANNEE, "semestres": semestres,
                "resume": {"moyenne": res.moyenne, "rang": res.rang, "nb": len(self.evalues),
                           "decision": res.decision, "credits": res.credits,
                           "total_credits": self.total_credits(), "compense": res.compense,
                           "manquantes": res.manquantes, "moy_semestres": res.moy_semestres}}

    # ---- procès-verbal ----------------------------------------------------
    def rapport(self):
        c = self.classe
        ev, eff, tot = self.evalues, self.effectifs(), self.total_credits()
        L_ = 86
        L = ["=" * L_, f"PROCÈS-VERBAL DE DÉLIBÉRATION - {self.titre}".center(L_), "=" * L_,
             f"Classe              : {c.nom}",
             f"Date                : {datetime.now():%d/%m/%Y}",
             f"Effectif total      : {len(self.resultats)}",
             f"Étudiants évalués   : {len(ev)}",
             f"Dossiers incomplets : {eff[INCOMPLET]}",
             f"Crédits             : {fmt_auto(tot)}", "",
             "Barème de décision",
             f"  Admis      : moyenne >= {fmt(self.seuil_admis)}",
             f"  Rattrapage : {fmt(self.seuil_rattrapage)} <= moyenne < {fmt(self.seuil_admis)}",
             f"  Ajourné    : moyenne < {fmt(self.seuil_rattrapage)}", "",
             "Règle des crédits",
             f"  Matière validée (moyenne >= {fmt(SEUIL_VALIDATION)}) : ses crédits sont acquis.",
             f"  UE validée (moyenne d'UE >= {fmt(SEUIL_VALIDATION)}) : tous les crédits de l'UE sont acquis.",
             ("  Compensation : un étudiant Admis valide tous les crédits."
              if self.compensation else "  Pas de compensation globale."),
             "", "-" * L_, "RÉSULTATS GLOBAUX", "-" * L_,
             f"Admis      : {eff[ADMIS]}", f"Rattrapage : {eff[RATTRAPAGE]}", f"Ajournés   : {eff[AJOURNE]}",
             f"Taux de réussite : {fmt(self.taux_reussite())} %",
             f"Moyenne de la classe : {fmt(self.moyenne_classe())}",
             f"Crédits complets : {self.nb_valide()} étudiant(s)",
             f"Crédits moyens acquis : {fmt(self.credits_moyens())} / {fmt_auto(tot)}"]
        p, d = self.premier(), self.dernier()
        if p:
            L.append(f"Premier : {p.etudiant.nom_complet} ({p.etudiant.matricule}) - {fmt(p.moyenne)}/20")
            L.append(f"Dernier : {d.etudiant.nom_complet} ({d.etudiant.matricule}) - {fmt(d.moyenne)}/20")
        su = self.stats_ue()
        if su:
            L += ["", "-" * L_, "VALIDATION DES UNITÉS D'ENSEIGNEMENT", "-" * L_]
            for s in su:
                L.append(f"  {s['code']:<8}{s['intitule'][:34]:<36}{fmt_auto(s['credits']):>4} cr. : "
                         f"{s['validees']} validée(s) sur {s['evalues']} évalué(s)")
        codes_sem = [sub.semestre for sub in self.subs] if self.semestre == ANNEE else []
        entete = f"{'Rang':<6}{'Matricule':<12}{'Nom et prénom':<28}" + "".join(f"{'Moy.' + s:>8}" for s in codes_sem)
        entete += f"{'Moyenne':>9}{'Crédits':>10}  Décision"
        L += ["", "-" * L_, "CLASSEMENT PAR ORDRE DE MÉRITE", "-" * L_, entete]
        for r in ev:
            cr = f"{fmt_auto(r.credits)}/{fmt_auto(tot)}"
            ligne = f"{r.rang:<6}{r.etudiant.matricule:<12}{r.etudiant.nom_complet[:27]:<28}"
            ligne += "".join(f"{fmt(r.moy_semestres.get(s)):>8}" for s in codes_sem)
            L.append(ligne + f"{fmt(r.moyenne):>9}{cr:>10}  {r.decision}")
        for titre, cle in (("ADMIS", ADMIS), ("ADMIS AU RATTRAPAGE", RATTRAPAGE), ("AJOURNÉS", AJOURNE)):
            L += ["", titre]
            noms = [f"  - {r.etudiant.nom_complet} ({fmt(r.moyenne)}) - "
                    f"{fmt_auto(r.credits)}/{fmt_auto(tot)} crédits" for r in ev if r.decision == cle]
            L += noms or ["  (aucun)"]
        inc = [r for r in self.resultats if r.moyenne is None]
        if inc:
            L += ["", "DOSSIERS INCOMPLETS (notes manquantes)"]
            for r in inc:
                L.append(f"  - {r.etudiant.nom_complet} : {', '.join(r.manquantes) or 'aucune matière'}")
        return "\n".join(L + ["", "=" * L_])

    # ---- export CSV -------------------------------------------------------
    def csv_texte(self):
        c, tot = self.classe, self.total_credits()
        sortie = io.StringIO()
        w = csv.writer(sortie, delimiter=";")
        cols, ordre = [], []
        for s in ([x.semestre for x in self.subs] if self.semestre == ANNEE else [self.semestre]):
            for u in c.ues_de(s):
                for m in c.matieres_ue(u.code):
                    if m.semestre == s:
                        cols.append(f"{m.code} [{u.code}] (coef {fmt_auto(m.coefficient)} - {fmt_auto(m.credits)} cr.)")
                        ordre.append(("m", m.code))
                cols.append(f"Moy. {u.code}")
                ordre.append(("u", u.code))
            for m in c.matieres_de(s):
                if not any(u.code == m.ue for u in c.ues_de(s)):
                    cols.append(f"{m.code} (coef {fmt_auto(m.coefficient)} - {fmt_auto(m.credits)} cr.)")
                    ordre.append(("m", m.code))
        sems = [x.semestre for x in self.subs] if self.semestre == ANNEE else []
        w.writerow(["Rang", "Matricule", "Nom", "Prénom", "Classe"] + cols + [f"Moy. {s}" for s in sems]
                   + ["Moyenne", f"Crédits acquis (sur {fmt_auto(tot)})", "Décision"])
        for r in self.resultats:
            vals = [fmt(r.moyennes.get(k) if t == "m" else r.ue_moyennes.get(k)) for t, k in ordre]
            w.writerow([r.rang or "", r.etudiant.matricule, r.etudiant.nom, r.etudiant.prenom, r.etudiant.classe]
                       + vals + [fmt(r.moy_semestres.get(s)) for s in sems]
                       + [fmt(r.moyenne), fmt_auto(r.credits), r.decision])
        return sortie.getvalue()


# ============================================================================
# 4. DONNÉES DE DÉMONSTRATION
# ============================================================================
def donnees_demo(nom="L1-DEMO") -> Classe:
    """10 étudiants, 2 semestres, 6 UE, 10 matières, 60 crédits, toutes les notes."""
    rnd = random.Random(2026)
    c = Classe(nom)
    c.semestres = [Semestre("S1", "Semestre 1"), Semestre("S2", "Semestre 2")]
    for i, (n, p) in enumerate([("Fall", "Aminata"), ("Diop", "Moussa"), ("Ndiaye", "Fatou"), ("Sow", "Ibrahima"),
                                ("Ba", "Khadija"), ("Sarr", "Cheikh"), ("Gueye", "Awa"), ("Diallo", "Mamadou"),
                                ("Faye", "Mariama"), ("Thiam", "Ousmane")], start=1):
        c.etudiants[f"DEMO{i:03d}"] = Etudiant(f"DEMO{i:03d}", n, p, nom)
    for code, intit, sem in [("UE11", "Fondamentaux de l'informatique", "S1"),
                             ("UE12", "Mathématiques et outils", "S1"),
                             ("UE13", "Langues et communication", "S1"),
                             ("UE21", "Programmation et données", "S2"),
                             ("UE22", "Systèmes et réseaux", "S2"),
                             ("UE23", "Anglais et projet", "S2")]:
        c.ues.append(UE(code, intit, sem))
    for code, intit, coef, cred, ue, sem in [
            ("ALG1", "Algorithmique", 4, 7, "UE11", "S1"), ("PYTH", "Programmation Python", 4, 7, "UE11", "S1"),
            ("ANA1", "Analyse mathématique", 3, 6, "UE12", "S1"), ("ARCH", "Architecture des ordinateurs", 3, 6, "UE12", "S1"),
            ("ANGL", "Anglais 1", 2, 4, "UE13", "S1"),
            ("ALG2", "Structures de données", 4, 7, "UE21", "S2"), ("BDD1", "Bases de données", 4, 7, "UE21", "S2"),
            ("SYS1", "Systèmes d'exploitation", 3, 6, "UE22", "S2"), ("RES1", "Réseaux", 3, 6, "UE22", "S2"),
            ("ANG2", "Anglais 2", 2, 4, "UE23", "S2")]:
        c.matieres.append(Matiere(code, intit, coef, cred, ue, sem))
    for e in c.etudiants.values():
        niveau = rnd.uniform(6.5, 15.5)
        for m in c.matieres:
            n = c.notes.setdefault((e.matricule, m.code), Note())
            for t in Note.TYPES:
                setattr(n, t, round(max(0.0, min(20.0, rnd.gauss(niveau, 2.5))) * 4) / 4)
    return c


# ============================================================================
# 5. BASE DE DONNÉES (SQLite, mode WAL : lectures et écritures simultanées)
# ============================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS classes(nom TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS semestres(classe TEXT REFERENCES classes(nom) ON DELETE CASCADE,
    code TEXT, intitule TEXT, PRIMARY KEY(classe, code));
CREATE TABLE IF NOT EXISTS etudiants(matricule TEXT PRIMARY KEY, nom TEXT, prenom TEXT,
    classe TEXT REFERENCES classes(nom) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS ues(classe TEXT REFERENCES classes(nom) ON DELETE CASCADE,
    code TEXT, intitule TEXT, semestre TEXT, PRIMARY KEY(classe, code));
CREATE TABLE IF NOT EXISTS matieres(classe TEXT REFERENCES classes(nom) ON DELETE CASCADE,
    code TEXT, intitule TEXT, coefficient REAL, credits REAL, ue TEXT DEFAULT '', semestre TEXT DEFAULT 'S1',
    PRIMARY KEY(classe, code));
CREATE TABLE IF NOT EXISTS notes(classe TEXT REFERENCES classes(nom) ON DELETE CASCADE,
    matricule TEXT REFERENCES etudiants(matricule) ON DELETE CASCADE, code TEXT,
    devoir REAL, tp REAL, examen REAL, par TEXT, maj TEXT, PRIMARY KEY(classe, matricule, code));
CREATE TABLE IF NOT EXISTS meta(cle TEXT PRIMARY KEY, valeur INTEGER);
INSERT OR IGNORE INTO meta VALUES('version', 0);
"""


def connect():
    cx = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    cx.row_factory = sqlite3.Row
    cx.execute("PRAGMA busy_timeout=15000")
    cx.execute("PRAGMA foreign_keys=ON")
    return cx


def init_db():
    cx = connect()
    cx.execute("PRAGMA journal_mode=WAL")
    cx.execute("PRAGMA synchronous=NORMAL")
    cx.executescript(SCHEMA)
    cx.close()


def creer_classe_vide(cx, nom):
    cx.execute("INSERT INTO classes VALUES(?)", (nom,))
    cx.executemany("INSERT INTO semestres VALUES(?,?,?)", [(nom, "S1", "Semestre 1"), (nom, "S2", "Semestre 2")])


def ecrire(fn):
    """Exécute fn(cx) dans UNE courte transaction d'écriture + incrémente la version."""
    cx = connect()
    try:
        cx.execute("BEGIN IMMEDIATE")
        res = fn(cx)
        cx.execute("UPDATE meta SET valeur=valeur+1 WHERE cle='version'")
        cx.execute("COMMIT")
        return res
    except Exception:
        try:
            cx.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        cx.close()


def lire(fn):
    cx = connect()
    try:
        return fn(cx)
    finally:
        cx.close()


def version(cx):
    return cx.execute("SELECT valeur FROM meta WHERE cle='version'").fetchone()[0]


def charger_classe(cx, nom):
    if not cx.execute("SELECT 1 FROM classes WHERE nom=?", (nom,)).fetchone():
        return None, {}
    c = Classe(nom)
    for r in cx.execute("SELECT * FROM etudiants WHERE classe=?", (nom,)):
        c.etudiants[r["matricule"]] = Etudiant(r["matricule"], r["nom"], r["prenom"], r["classe"])
    for r in cx.execute("SELECT * FROM semestres WHERE classe=? ORDER BY code", (nom,)):
        c.semestres.append(Semestre(r["code"], r["intitule"]))
    for r in cx.execute("SELECT * FROM ues WHERE classe=? ORDER BY semestre, code", (nom,)):
        c.ues.append(UE(r["code"], r["intitule"], r["semestre"]))
    for r in cx.execute("SELECT * FROM matieres WHERE classe=? ORDER BY semestre, ue, code", (nom,)):
        c.matieres.append(Matiere(r["code"], r["intitule"], r["coefficient"], r["credits"], r["ue"], r["semestre"]))
    par = {}
    for r in cx.execute("SELECT * FROM notes WHERE classe=?", (nom,)):
        c.notes[(r["matricule"], r["code"])] = Note(r["devoir"], r["tp"], r["examen"])
        par[(r["matricule"], r["code"])] = (r["par"], r["maj"])
    return c, par


def enregistrer_classe(cx, c: Classe, par="démo"):
    """Écrit une Classe complète en base (utilisé pour la démo)."""
    cx.execute("INSERT INTO classes VALUES(?)", (c.nom,))
    cx.executemany("INSERT INTO semestres VALUES(?,?,?)", [(c.nom, s.code, s.intitule) for s in c.semestres])
    cx.executemany("INSERT INTO etudiants VALUES(?,?,?,?)",
                   [(e.matricule, e.nom, e.prenom, c.nom) for e in c.etudiants.values()])
    cx.executemany("INSERT INTO ues VALUES(?,?,?,?)", [(c.nom, u.code, u.intitule, u.semestre) for u in c.ues])
    cx.executemany("INSERT INTO matieres VALUES(?,?,?,?,?,?,?)",
                   [(c.nom, m.code, m.intitule, m.coefficient, m.credits, m.ue, m.semestre) for m in c.matieres])
    maj = datetime.now().strftime("%H:%M:%S")
    cx.executemany("INSERT INTO notes VALUES(?,?,?,?,?,?,?,?)",
                   [(c.nom, mat, code, n.devoir, n.tp, n.examen, par, maj) for (mat, code), n in c.notes.items()])


# ============================================================================
# 6. VUE JSON D'UNE CLASSE
# ============================================================================
def vue_classe(cx, nom, sem):
    c, par = charger_classe(cx, nom)
    if c is None:
        raise ValueError("Classe introuvable.")
    if sem != ANNEE and sem not in [s.code for s in c.semestres]:
        sem = ANNEE
    d = Deliberation(c, sem)
    eff, p, der = d.effectifs(), d.premier(), d.dernier()
    notes = {}
    for (mat, code), n in c.notes.items():
        notes[f"{mat}|{code}"] = {
            "devoir": n.devoir, "tp": n.tp, "examen": n.examen, "moyenne": n.moyenne(),
            "validee": c.matiere_validee(mat, code), "par": par[(mat, code)][0], "maj": par[(mat, code)][1]}
    return {
        "version": version(cx), "nom": c.nom, "sem": sem,
        "semestres": [{"code": s.code, "intitule": s.intitule,
                       "credits": c.total_credits(s.code), "nb_matieres": len(c.matieres_de(s.code))}
                      for s in c.semestres],
        "etudiants": [{"matricule": e.matricule, "nom": e.nom, "prenom": e.prenom, "classe": e.classe}
                      for e in sorted(c.etudiants.values(), key=lambda x: (x.nom, x.prenom))],
        "ues": [{"code": u.code, "intitule": u.intitule, "semestre": u.semestre,
                 "credits": c.credits_ue(u.code), "nb": len(c.matieres_ue(u.code)),
                 "coef": sum(m.coefficient for m in c.matieres_ue(u.code))} for u in c.ues],
        "matieres": [{"code": m.code, "intitule": m.intitule, "coefficient": m.coefficient,
                      "credits": m.credits, "ue": m.ue, "semestre": m.semestre} for m in c.matieres],
        "notes": notes,
        "resultats": [{"rang": r.rang, "matricule": r.etudiant.matricule, "nom": r.etudiant.nom,
                       "prenom": r.etudiant.prenom, "moyennes": r.moyennes, "ue_moyennes": r.ue_moyennes,
                       "ue_validees": r.ue_validees, "moy_semestres": r.moy_semestres, "moyenne": r.moyenne,
                       "credits": r.credits, "compense": r.compense, "decision": r.decision,
                       "manquantes": r.manquantes} for r in d.resultats],
        "stats": {"effectif": len(d.resultats), "evalues": len(d.evalues), "admis": eff[ADMIS],
                  "rattrapage": eff[RATTRAPAGE], "ajourne": eff[AJOURNE], "incomplet": eff[INCOMPLET],
                  "taux": d.taux_reussite(), "moyenne": d.moyenne_classe(), "credits": d.total_credits(),
                  "complets": d.nb_valide(), "credits_moyens": d.credits_moyens(),
                  "premier": {"nom": p.etudiant.nom_complet, "moyenne": p.moyenne} if p else None,
                  "dernier": {"nom": der.etudiant.nom_complet, "moyenne": der.moyenne} if der else None,
                  "ues": d.stats_ue()},
    }


# ============================================================================
# 7. API (une fonction par action)
# ============================================================================
@dataclass
class Brut:
    corps: bytes
    type: str
    entetes: dict = field(default_factory=dict)


ROUTES = {}
PRESENCE: dict[str, tuple[str, float]] = {}
PRESENCE_LOCK = threading.Lock()


def route(methode, chemin):
    def deco(fn):
        ROUTES[(methode, chemin)] = fn
        return fn
    return deco


def requis(b, *cles):
    for k in cles:
        if not str(b.get(k, "")).strip():
            raise ValueError(f"Champ obligatoire manquant : {k}.")


def sem_de(q):
    return (q.get("sem") or ANNEE).strip().upper() if q.get("sem") != ANNEE else ANNEE


def retour(nom, sem):
    return lire(lambda cx: vue_classe(cx, nom, sem))


@route("GET", "/api/poll")
def api_poll(h, q, b):
    maintenant = time.time()
    with PRESENCE_LOCK:
        PRESENCE[h.cid] = (h.user, maintenant)
        for k in [k for k, (_, t) in PRESENCE.items() if maintenant - t > 6]:
            del PRESENCE[k]
        noms = sorted(n for n, _ in PRESENCE.values())
    return {"version": lire(version), "en_ligne": noms}


@route("GET", "/api/classes")
def api_classes(h, q, b):
    """Liste LÉGÈRE des classes enregistrées (nom + effectifs). Aucune classe n'est chargée ni calculée ici :
    une classe n'est « appelée » (api_classe) que lorsque l'utilisateur l'ouvre."""
    def r(cx):
        lignes = cx.execute(
            "SELECT c.nom,"
            " (SELECT COUNT(*) FROM etudiants e WHERE e.classe=c.nom) AS nb_etudiants,"
            " (SELECT COUNT(*) FROM semestres s WHERE s.classe=c.nom) AS nb_semestres,"
            " (SELECT COUNT(*) FROM ues u WHERE u.classe=c.nom) AS nb_ues,"
            " (SELECT COUNT(*) FROM matieres m WHERE m.classe=c.nom) AS nb_matieres,"
            " (SELECT COUNT(*) FROM notes n WHERE n.classe=c.nom) AS nb_notes"
            " FROM classes c ORDER BY c.nom").fetchall()
        return {"classes": [x["nom"] for x in lignes], "resume": [dict(x) for x in lignes],
                "version": version(cx)}
    return lire(r)


@route("GET", "/api/classe")
def api_classe(h, q, b):
    return retour(q.get("nom", ""), sem_de(q))


@route("POST", "/api/classe")
def api_classe_creer(h, q, b):
    requis(b, "nom")
    nom, modele = b["nom"].strip(), (b.get("copier_de") or "").strip()

    def w(cx):
        if cx.execute("SELECT 1 FROM classes WHERE nom=?", (nom,)).fetchone():
            raise ValueError("Cette classe existe déjà.")
        creer_classe_vide(cx, nom)
        if modele:
            cx.execute("DELETE FROM semestres WHERE classe=?", (nom,))
            for t in ("semestres", "ues", "matieres"):
                cols = [r["name"] for r in cx.execute(f"PRAGMA table_info({t})")]
                lst = ",".join(cols[1:])
                cx.execute(f"INSERT INTO {t}(classe,{lst}) SELECT ?,{lst} FROM {t} WHERE classe=?", (nom, modele))
    ecrire(w)
    return {"ok": True, "nom": nom}


@route("DELETE", "/api/classe")
def api_classe_suppr(h, q, b):
    def w(cx):
        cx.execute("DELETE FROM classes WHERE nom=?", (q.get("nom", ""),))
    ecrire(w)
    return {"ok": True}


# ---- semestres --------------------------------------------------------------
@route("POST", "/api/semestre")
def api_semestre_ajouter(h, q, b):
    requis(b, "classe", "code")
    s = Semestre(b["code"], b.get("intitule", ""))

    def w(cx):
        if cx.execute("SELECT 1 FROM semestres WHERE classe=? AND code=?", (b["classe"], s.code)).fetchone():
            raise ValueError(f"Le semestre {s.code} existe déjà.")
        cx.execute("INSERT INTO semestres VALUES(?,?,?)", (b["classe"], s.code, s.intitule))
    ecrire(w)
    return retour(b["classe"], sem_de(q))


@route("PUT", "/api/semestre")
def api_semestre_modifier(h, q, b):
    requis(b, "classe", "code", "intitule")
    ecrire(lambda cx: cx.execute("UPDATE semestres SET intitule=? WHERE classe=? AND code=?",
                                 (b["intitule"].strip(), b["classe"], b["code"].strip().upper())))
    return retour(b["classe"], sem_de(q))


@route("DELETE", "/api/semestre")
def api_semestre_suppr(h, q, b):
    cl, code = q.get("classe", ""), q.get("code", "").upper()

    def w(cx):
        cx.execute("DELETE FROM notes WHERE classe=? AND code IN (SELECT code FROM matieres WHERE classe=? AND semestre=?)",
                   (cl, cl, code))
        cx.execute("DELETE FROM matieres WHERE classe=? AND semestre=?", (cl, code))
        cx.execute("DELETE FROM ues WHERE classe=? AND semestre=?", (cl, code))
        cx.execute("DELETE FROM semestres WHERE classe=? AND code=?", (cl, code))
    ecrire(w)
    return retour(cl, ANNEE)


# ---- étudiants --------------------------------------------------------------
@route("POST", "/api/etudiant")
def api_etudiant_ajouter(h, q, b):
    e = Etudiant(b.get("matricule", ""), b.get("nom", ""), b.get("prenom", ""), b.get("classe", ""))

    def w(cx):
        if not cx.execute("SELECT 1 FROM classes WHERE nom=?", (e.classe,)).fetchone():
            raise ValueError("Classe inconnue.")
        if cx.execute("SELECT 1 FROM etudiants WHERE matricule=?", (e.matricule,)).fetchone():
            raise ValueError(f"Le matricule {e.matricule} est déjà utilisé.")
        cx.execute("INSERT INTO etudiants VALUES(?,?,?,?)", (e.matricule, e.nom, e.prenom, e.classe))
    ecrire(w)
    return retour(e.classe, sem_de(q))


@route("PUT", "/api/etudiant")
def api_etudiant_modifier(h, q, b):
    requis(b, "matricule", "nom", "prenom")
    mat, nom, pre = b["matricule"].strip().upper(), b["nom"].strip().upper(), b["prenom"].strip().title()

    def w(cx):
        r = cx.execute("SELECT classe FROM etudiants WHERE matricule=?", (mat,)).fetchone()
        if not r:
            raise ValueError("Étudiant introuvable.")
        cx.execute("UPDATE etudiants SET nom=?, prenom=? WHERE matricule=?", (nom, pre, mat))
        return r["classe"]
    return retour(ecrire(w), sem_de(q))


@route("DELETE", "/api/etudiant")
def api_etudiant_suppr(h, q, b):
    def w(cx):
        r = cx.execute("SELECT classe FROM etudiants WHERE matricule=?", (q.get("matricule", "").upper(),)).fetchone()
        cx.execute("DELETE FROM etudiants WHERE matricule=?", (q.get("matricule", "").upper(),))
        return r["classe"] if r else q.get("classe", "")
    return retour(ecrire(w), sem_de(q))


# ---- UE -----------------------------------------------------------------------
@route("POST", "/api/ue")
def api_ue_ajouter(h, q, b):
    requis(b, "classe")
    u = UE(b.get("code", ""), b.get("intitule", ""), b.get("semestre", ""))

    def w(cx):
        if not cx.execute("SELECT 1 FROM semestres WHERE classe=? AND code=?", (b["classe"], u.semestre)).fetchone():
            raise ValueError("Semestre inconnu.")
        if cx.execute("SELECT 1 FROM ues WHERE classe=? AND code=?", (b["classe"], u.code)).fetchone():
            raise ValueError(f"L'UE {u.code} existe déjà.")
        cx.execute("INSERT INTO ues VALUES(?,?,?,?)", (b["classe"], u.code, u.intitule, u.semestre))
    ecrire(w)
    return retour(b["classe"], sem_de(q))


@route("PUT", "/api/ue")
def api_ue_modifier(h, q, b):
    requis(b, "classe", "code")
    u = UE(b["code"], b.get("intitule", ""), b.get("semestre", ""))

    def w(cx):
        if not cx.execute("SELECT 1 FROM ues WHERE classe=? AND code=?", (b["classe"], u.code)).fetchone():
            raise ValueError("UE introuvable.")
        cx.execute("UPDATE ues SET intitule=?, semestre=? WHERE classe=? AND code=?",
                   (u.intitule, u.semestre, b["classe"], u.code))
        cx.execute("UPDATE matieres SET semestre=? WHERE classe=? AND ue=?", (u.semestre, b["classe"], u.code))
    ecrire(w)
    return retour(b["classe"], sem_de(q))


@route("DELETE", "/api/ue")
def api_ue_suppr(h, q, b):
    cl, code = q.get("classe", ""), q.get("code", "").upper()

    def w(cx):
        cx.execute("UPDATE matieres SET ue='' WHERE classe=? AND ue=?", (cl, code))   # les matières restent
        cx.execute("DELETE FROM ues WHERE classe=? AND code=?", (cl, code))
    ecrire(w)
    return retour(cl, sem_de(q))


# ---- matières -------------------------------------------------------------------
def _matiere_depuis(b):
    return Matiere(b.get("code", ""), b.get("intitule", ""), lire_nombre(b.get("coefficient"), "Le coefficient"),
                   lire_nombre(b.get("credits"), "Les crédits", defaut=-1) if str(b.get("credits", "")).strip() else None,
                   b.get("ue", ""), b.get("semestre", ""))


def _verifier_rattachement(cx, cl, m):
    if m.ue:
        u = cx.execute("SELECT semestre FROM ues WHERE classe=? AND code=?", (cl, m.ue)).fetchone()
        if not u:
            raise ValueError("UE inconnue.")
        m.semestre = u["semestre"]                    # une matière suit le semestre de son UE
    if not cx.execute("SELECT 1 FROM semestres WHERE classe=? AND code=?", (cl, m.semestre)).fetchone():
        raise ValueError("Choisissez un semestre valide pour la matière.")


@route("POST", "/api/matiere")
def api_matiere_ajouter(h, q, b):
    requis(b, "classe")
    m = _matiere_depuis(b)

    def w(cx):
        _verifier_rattachement(cx, b["classe"], m)
        if cx.execute("SELECT 1 FROM matieres WHERE classe=? AND code=?", (b["classe"], m.code)).fetchone():
            raise ValueError(f"La matière {m.code} existe déjà.")
        cx.execute("INSERT INTO matieres VALUES(?,?,?,?,?,?,?)",
                   (b["classe"], m.code, m.intitule, m.coefficient, m.credits, m.ue, m.semestre))
    ecrire(w)
    return retour(b["classe"], sem_de(q))


@route("PUT", "/api/matiere")
def api_matiere_modifier(h, q, b):
    requis(b, "classe", "code")
    m = _matiere_depuis(b)

    def w(cx):
        _verifier_rattachement(cx, b["classe"], m)
        if not cx.execute("SELECT 1 FROM matieres WHERE classe=? AND code=?", (b["classe"], m.code)).fetchone():
            raise ValueError("Matière introuvable.")
        cx.execute("UPDATE matieres SET intitule=?, coefficient=?, credits=?, ue=?, semestre=? WHERE classe=? AND code=?",
                   (m.intitule, m.coefficient, m.credits, m.ue, m.semestre, b["classe"], m.code))
    ecrire(w)
    return retour(b["classe"], sem_de(q))


@route("DELETE", "/api/matiere")
def api_matiere_suppr(h, q, b):
    cl, code = q.get("classe", ""), q.get("code", "").upper()

    def w(cx):
        cx.execute("DELETE FROM notes WHERE classe=? AND code=?", (cl, code))
        cx.execute("DELETE FROM matieres WHERE classe=? AND code=?", (cl, code))
    ecrire(w)
    return retour(cl, sem_de(q))


# ---- notes : UNE cellule = UNE écriture indépendante -------------------------------
@route("PUT", "/api/note")
def api_note(h, q, b):
    requis(b, "classe", "matricule", "code", "type")
    t, valeur = b["type"], lire_note(b.get("valeur"))
    if t not in Note.TYPES:
        raise ValueError("Type de note inconnu.")
    cl, mat, code = b["classe"], b["matricule"].upper(), b["code"].upper()
    maj = datetime.now().strftime("%H:%M:%S")

    def w(cx):
        if not cx.execute("SELECT 1 FROM etudiants WHERE matricule=? AND classe=?", (mat, cl)).fetchone():
            raise ValueError("Étudiant inconnu.")
        if not cx.execute("SELECT 1 FROM matieres WHERE classe=? AND code=?", (cl, code)).fetchone():
            raise ValueError("Matière inconnue.")
        cx.execute("INSERT OR IGNORE INTO notes(classe,matricule,code) VALUES(?,?,?)", (cl, mat, code))
        cx.execute(f"UPDATE notes SET {t}=?, par=?, maj=? WHERE classe=? AND matricule=? AND code=?",
                   (valeur, h.user, maj, cl, mat, code))      # t est validé : pas d'injection possible
        cx.execute("DELETE FROM notes WHERE classe=? AND matricule=? AND code=? "
                   "AND devoir IS NULL AND tp IS NULL AND examen IS NULL", (cl, mat, code))
    ecrire(w)
    return retour(cl, sem_de(q))


# ---- relevé, PV, CSV, démo --------------------------------------------------------
def _delib(cx, q):
    c, _ = charger_classe(cx, q.get("classe", ""))
    if c is None:
        raise ValueError("Classe introuvable.")
    sem = sem_de(q)
    return Deliberation(c, sem if sem in [s.code for s in c.semestres] else ANNEE)


@route("GET", "/api/releve")
def api_releve(h, q, b):
    return lire(lambda cx: _delib(cx, q).releve(q.get("matricule", "").upper()))


@route("GET", "/api/pv")
def api_pv(h, q, b):
    return Brut(lire(lambda cx: _delib(cx, q).rapport()).encode("utf-8"), "text/plain; charset=utf-8")


@route("GET", "/api/export.csv")
def api_csv(h, q, b):
    d = lire(lambda cx: _delib(cx, q))
    nom = f"resultats_{d.classe.nom}_{d.semestre}.csv".replace(" ", "_")
    return Brut(d.csv_texte().encode("utf-8-sig"), "text/csv; charset=utf-8",
                {"Content-Disposition": f'attachment; filename="{nom}"'})


@route("POST", "/api/demo")
def api_demo(h, q, b):
    def w(cx):
        cx.execute("DELETE FROM classes WHERE nom='L1-DEMO'")
        cx.execute("DELETE FROM etudiants WHERE matricule LIKE 'DEMO%'")
        enregistrer_classe(cx, donnees_demo("L1-DEMO"), h.user)
    ecrire(w)
    return retour("L1-DEMO", ANNEE)


# ============================================================================
# 8. SERVEUR HTTP (un thread par requête : personne n'attend personne)
# ============================================================================
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    @property
    def user(self):
        return (unquote(self.headers.get("X-User", "")).strip() or "Anonyme")[:30]

    @property
    def cid(self):
        return (self.headers.get("X-Client", "") or self.client_address[0])[:30]

    def _envoyer(self, code, corps, type_, entetes=None):
        self.send_response(code)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(corps)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (entetes or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(corps)

    def _json(self, code, obj):
        self._envoyer(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _traiter(self, methode):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        n = int(self.headers.get("Content-Length") or 0)
        brut = self.rfile.read(n) if n else b""
        if methode == "GET" and u.path == "/":
            return self._envoyer(200, PAGE.replace("__VERSION__", VERSION_APP.split(" - ")[0]).encode("utf-8"), "text/html; charset=utf-8")
        fn = ROUTES.get((methode, u.path))
        if not fn:
            return self._json(404, {"erreur": "Introuvable."})
        try:
            corps = json.loads(brut) if brut else {}
            res = fn(self, q, corps)
        except ValueError as err:
            return self._json(400, {"erreur": str(err)})
        except sqlite3.OperationalError as err:
            return self._json(503, {"erreur": f"Base momentanément occupée, réessayez ({err})."})
        except Exception:
            traceback.print_exc()
            return self._json(500, {"erreur": "Erreur interne du serveur."})
        if isinstance(res, Brut):
            return self._envoyer(200, res.corps, res.type, res.entetes)
        self._json(200, res)

    def do_GET(self):
        self._traiter("GET")

    def do_POST(self):
        self._traiter("POST")

    def do_PUT(self):
        self._traiter("PUT")

    def do_DELETE(self):
        self._traiter("DELETE")


def adresse_reseau():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


# ============================================================================
# 9. INTERFACE WEB (HTML + CSS + JavaScript, sans aucune dépendance externe)
# ============================================================================
PAGE = r"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Gestion pédagogique</title>
<style>
:root{--bleu:#1f3a5f;--bleu2:#2d5287;--ciel:#e8eef7;--bg:#f3f6fb;--carte:#fff;--txt:#1d2733;--mut:#6b7788;--bord:#dde4ee;
--ok:#1e8e4e;--okbg:#e3f4e6;--warn:#b8740a;--warnbg:#fff1d6;--ko:#c53030;--kobg:#fbe0e0;--na:#7a8594;--nabg:#eceff3;--or:#e8a317}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 "Segoe UI",system-ui,sans-serif;background:var(--bg);color:var(--txt)}
.top{background:linear-gradient(120deg,var(--bleu),var(--bleu2));color:#fff;padding:10px 20px;display:flex;gap:18px;align-items:center;flex-wrap:wrap;position:sticky;top:0;z-index:20;box-shadow:0 2px 8px #0003}
.brand{display:flex;gap:10px;align-items:center}.logo{width:38px;height:38px;border-radius:10px;background:#fff;color:var(--bleu);font-weight:800;display:grid;place-items:center}
.brand small{display:block;opacity:.75;font-size:11px}.ctx{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.ctx label{font-size:12px;opacity:.8}
.top select,.top .btn{background:#ffffff1f;color:#fff;border:1px solid #ffffff44}.top select option{color:#000}
.who{margin-left:auto;display:flex;gap:8px;align-items:center}
.pill{padding:4px 10px;border-radius:99px;background:#ffffff26;font-size:12px;cursor:default}.pill.off{background:#c5303066}
.tabs{display:flex;gap:6px;padding:12px 20px 0;overflow-x:auto}
.tab{padding:9px 16px;border-radius:10px 10px 0 0;background:#e3e9f3;color:var(--bleu);cursor:pointer;font-weight:600;white-space:nowrap;border:0}
.tab.on{background:var(--carte);box-shadow:0 -2px 0 var(--or) inset}
main{background:var(--carte);margin:0 20px 20px;padding:18px;border-radius:0 12px 12px 12px;min-height:60vh;box-shadow:0 2px 10px #0001}
h3{margin:0 0 10px;color:var(--bleu)}h4{margin:14px 0 6px;color:var(--bleu)}.muted{color:var(--mut)}
.grid2{display:grid;grid-template-columns:320px 1fr;gap:16px}@media(max-width:900px){.grid2{grid-template-columns:1fr}}
.card{border:1px solid var(--bord);border-radius:12px;padding:14px;background:#fff}.cardhead{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:8px;flex-wrap:wrap}
label.l{display:block;font-size:12px;color:var(--mut);margin:8px 0 2px;font-weight:600}
input,select{font:inherit;padding:7px 9px;border:1px solid var(--bord);border-radius:8px;width:100%;background:#fff;color:var(--txt)}
input:focus,select:focus{outline:2px solid #2d528755;border-color:var(--bleu2)}
.row{display:flex;gap:8px;margin-top:12px;flex-wrap:wrap}.row>*{flex:1}
.btn{font:inherit;font-weight:600;padding:8px 14px;border-radius:8px;border:1px solid var(--bord);background:#fff;color:var(--bleu);cursor:pointer;width:auto;text-decoration:none;display:inline-block;text-align:center}
.btn:hover{filter:brightness(.96)}.btn.primary{background:var(--bleu);color:#fff;border-color:var(--bleu)}.btn.ghost{background:transparent}.btn.danger{color:var(--ko)}.top .btn.danger{color:#ffd0d0}
.btn.gold{background:var(--or);border-color:var(--or);color:#2b1d00}
.tablewrap{overflow:auto;max-height:62vh;border:1px solid var(--bord);border-radius:10px}
table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:7px 9px;border-bottom:1px solid #edf1f7;text-align:center;white-space:nowrap}
th{background:var(--bleu);color:#fff;position:sticky;top:0;z-index:2;font-weight:600}th.ue{background:var(--bleu2)}th.sub{background:#3c64a0;top:33px}
td.l,th.l{text-align:left}tbody tr:hover{background:#f4f8ff}tr.sel{background:#e0ecff!important}tr.clic{cursor:pointer}
.badge{padding:2px 10px;border-radius:99px;font-weight:700;font-size:12px;display:inline-block}
.b-Admis{background:var(--okbg);color:var(--ok)}.b-Rattrapage{background:var(--warnbg);color:var(--warn)}.b-Ajourné{background:var(--kobg);color:var(--ko)}.b-Incomplet{background:var(--nabg);color:var(--na)}
tr.d-Admis td:first-child{box-shadow:4px 0 0 var(--ok) inset}tr.d-Rattrapage td:first-child{box-shadow:4px 0 0 var(--or) inset}tr.d-Ajourné td:first-child{box-shadow:4px 0 0 var(--ko) inset}
.low{color:var(--ko);font-weight:700}.good{color:var(--ok);font-weight:700}.ueval{background:var(--okbg);font-weight:700}.uenon{background:var(--kobg);font-weight:700}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.kpi{border-radius:12px;padding:12px 14px;background:linear-gradient(135deg,#f7faff,#e8eef7);border:1px solid var(--bord)}.kpi b{display:block;font-size:22px;color:var(--bleu)}.kpi span{font-size:12px;color:var(--mut)}
.kpi.ok b{color:var(--ok)}.kpi.warn b{color:var(--warn)}.kpi.ko b{color:var(--ko)}
.dash{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px}.donutbox{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.donut{width:160px;height:160px}.dn{font-size:20px;font-weight:700;fill:var(--bleu)}.dl{font-size:9px;fill:var(--mut)}
.leg div{display:flex;align-items:center;gap:8px;margin:4px 0}.leg i{width:12px;height:12px;border-radius:3px;display:inline-block}
.bar{display:grid;grid-template-columns:150px 1fr 48px;gap:8px;align-items:center;margin:4px 0;font-size:12.5px}.bar .t{background:#edf1f7;border-radius:6px;height:14px;position:relative;overflow:hidden}
.bar .t i{display:block;height:100%;border-radius:6px}.bar .t u{position:absolute;left:50%;top:0;bottom:0;border-left:2px dashed #0005}
.podium{display:flex;gap:10px;align-items:flex-end;justify-content:center;margin-top:6px}.pod{text-align:center;border-radius:10px 10px 0 0;padding:8px 10px;color:#fff;min-width:110px}
.pod.p1{background:linear-gradient(#f2b632,#d89a10);height:120px}.pod.p2{background:linear-gradient(#9aa8bb,#7b8a9f);height:96px}.pod.p3{background:linear-gradient(#cd8b5a,#b0703f);height:78px}.pod b{display:block;font-size:20px}
input.cell{width:84px;text-align:center;padding:5px;border-radius:6px}input.cell.saving{background:#fff7dd}input.cell.saved{background:var(--okbg)}input.cell.bad{background:var(--kobg)}
@keyframes fl{0%{background:#ffe08a;box-shadow:0 0 0 3px #e8a31766}100%{background:#fff;box-shadow:none}}input.cell.flash{animation:fl 2.2s ease-out}
.chip{display:inline-block;background:var(--ciel);color:var(--bleu);border-radius:6px;padding:1px 7px;margin:1px;font-size:12px}
.ues{display:flex;flex-direction:column;gap:8px;margin:8px 0}.uebox{border:1px solid var(--bord);border-left:5px solid var(--bleu2);border-radius:8px;padding:8px 10px;background:#fafcff;cursor:pointer}.uebox:hover{background:#f0f6ff}
#toasts{position:fixed;right:16px;bottom:16px;display:flex;flex-direction:column;gap:8px;z-index:100}.toast{background:var(--bleu);color:#fff;padding:10px 16px;border-radius:10px;box-shadow:0 4px 14px #0004;max-width:360px}.toast.err{background:var(--ko)}
.overlay{position:fixed;inset:0;background:#0007;display:grid;place-items:center;z-index:50;padding:14px}.modal{background:#fff;border-radius:14px;padding:20px;max-width:960px;width:100%;max-height:92vh;overflow:auto}
.modal.small{max-width:420px}.recap{background:var(--ciel);border-radius:10px;padding:10px 14px;margin:10px 0;font-weight:600;color:var(--bleu)}
pre.pv{background:#fbfcfe;border:1px solid var(--bord);border-radius:10px;padding:14px;overflow:auto;max-height:66vh;font:12.5px/1.4 "Courier New",monospace}
.clsgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px}
.clscard{border:1px solid var(--bord);border-radius:12px;padding:14px;background:linear-gradient(135deg,#fff,#f2f6fc);border-left:5px solid var(--bleu2)}
.clscard.on{border-left-color:var(--or);box-shadow:0 0 0 2px #e8a31755}.clscard h4{margin:0 0 6px;font-size:17px}
.clscard .nums{display:flex;gap:6px;flex-wrap:wrap;margin:6px 0 10px}.clscard .row{margin-top:6px}.clscard .btn{padding:6px 10px;white-space:nowrap}
.empty{text-align:center;color:var(--mut);padding:40px 10px}.warnmsg{background:var(--warnbg);color:var(--warn);padding:8px 12px;border-radius:8px;margin-bottom:10px;font-weight:600}
@media print{.top,.tabs,#toasts,.noprint{display:none!important}main{margin:0;box-shadow:none}.overlay{position:static;background:none;display:block}.modal{max-height:none;overflow:visible}}
</style></head><body>
<header class="top">
 <div class="brand"><div class="logo">GP</div><div><b>Gestion pédagogique</b><small>Semestres · UE · Crédits · Délibérations · __VERSION__</small></div></div>
 <div class="ctx"><label>Classe</label><select id="selClasse" style="width:150px"></select>
  <label>Semestre</label><select id="selSem" style="width:170px"></select>
  <button class="btn ghost" id="bNew">＋ Classe</button><button class="btn ghost danger" id="bDel">Supprimer</button></div>
 <div class="who"><span class="pill" id="online">…</span><button class="btn ghost" id="bUser"></button></div>
</header>
<nav class="tabs" id="tabs"></nav>
<main id="view"></main>
<div id="toasts"></div><div id="modalRoot"></div>
<script>
"use strict";
const $=s=>document.querySelector(s);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt=(v,d=2)=>(v==null||v==='')?'':Number(v).toFixed(d).replace('.',',');
const fa=v=>v==null?'':(Number.isInteger(+v)?String(+v):fmt(v));
const TABS=[['cls','Mes classes'],['dash','Tableau de bord'],['etu','Étudiants'],['mat','Semestres, UE et matières'],['notes','Saisie des notes'],['res','Résultats'],['delib','Délibération']];
const COUL={Admis:'#1e8e4e',Rattrapage:'#e8a317',Ajourné:'#c53030',Incomplet:'#9aa5b4'};
const rid=()=>Math.random().toString(36).slice(2,10);
const S={user:localStorage.getItem('gp_user')||'',cid:sessionStorage.getItem('gp_cid')||rid(),classes:[],resume:[],classe:localStorage.getItem('gp_classe')||'',
 sem:localStorage.getItem('gp_sem')||'ANNEE',data:null,version:-1,tab:localStorage.getItem('gp_tab')||'cls',matNotes:'',built:{},sigNotes:''};
sessionStorage.setItem('gp_cid',S.cid);

async function api(m,url,body){
  const r=await fetch(url,{method:m,headers:{'Content-Type':'application/json','X-User':encodeURIComponent(S.user||'Anonyme'),'X-Client':S.cid},body:body?JSON.stringify(body):undefined});
  const ct=r.headers.get('content-type')||'';const d=ct.includes('json')?await r.json():await r.text();
  if(!r.ok)throw new Error((d&&d.erreur)||'Erreur serveur');return d;
}
function toast(msg,err){const t=document.createElement('div');t.className='toast'+(err?' err':'');t.textContent=msg;$('#toasts').appendChild(t);setTimeout(()=>t.remove(),err?5000:2600)}
function modal(html,cls){const r=$('#modalRoot');r.innerHTML=`<div class="overlay"><div class="modal ${cls||''}">${html}</div></div>`;
  r.querySelector('.overlay').addEventListener('mousedown',e=>{if(e.target.classList.contains('overlay'))closeModal()})}
function closeModal(){$('#modalRoot').innerHTML=''}
async function act(fn){try{return await fn()}catch(e){toast(e.message,true)}}
const qs=()=>`classe=${encodeURIComponent(S.classe)}&sem=${encodeURIComponent(S.sem)}`;

/* ---------- données ---------- */
async function loadClasses(){const r=await api('GET','/api/classes');S.classes=r.classes;S.resume=r.resume||[];
  if(!S.classes.includes(S.classe))S.classe='';}          // la liste est légère : aucune classe n'est chargée ici
async function loadData(){if(!S.classe){S.data=null;renderAll();return}   // on n'appelle QUE la classe ouverte
  applyData(await api('GET',`/api/classe?nom=${encodeURIComponent(S.classe)}&sem=${encodeURIComponent(S.sem)}`),true)}
function applyData(d,force){if(!force&&d.version<S.version)return;S.data=d;S.version=d.version;
  if(S.sem!==d.sem){S.sem=d.sem;localStorage.setItem('gp_sem',S.sem)}renderAll()}
async function refresh(){await loadClasses();await loadData();
  if(!S.classe&&S.tab!=='cls'){S.tab='cls';localStorage.setItem('gp_tab','cls');S.built={};renderAll()}}
async function ouvrirClasse(nom){S.classe=nom;localStorage.setItem('gp_classe',nom);S.built={};S.pvKey='';S.sigNotes='';
  await act(async()=>{await loadData();showTab('dash')})}
async function poll(){
  try{const r=await api('GET','/api/poll?v='+S.version);
    const n=r.en_ligne.length;const p=$('#online');p.className='pill';p.textContent='● '+n+' en ligne';p.title=r.en_ligne.join(', ');
    if(r.version!==S.version)await refresh();
  }catch(e){const p=$('#online');p.className='pill off';p.textContent='● Hors ligne'}
  setTimeout(poll,1500)}

/* ---------- en-tête ---------- */
function setOptions(sel,opts,val){const sig=JSON.stringify(opts);if(sel.dataset.sig!==sig){sel.innerHTML=opts.map(o=>`<option value="${esc(o[0])}">${esc(o[1])}</option>`).join('');sel.dataset.sig=sig}
  if(val!==undefined&&[...sel.options].some(o=>o.value===val))sel.value=val}
function renderHeader(){
  setOptions($('#selClasse'),[['','— Choisir une classe —'],...S.classes.map(c=>[c,c])],S.classe);
  const d=S.data;const sems=d?d.semestres.map(s=>[s.code,`${s.code} - ${s.intitule}`]):[];
  setOptions($('#selSem'),[['ANNEE','Année (bilan annuel)'],...sems],S.sem);
  $('#bUser').textContent='👤 '+(S.user||'?');
  $('#tabs').innerHTML=TABS.map(t=>`<button class="tab ${S.tab===t[0]?'on':''}" data-t="${t[0]}">${t[1]}</button>`).join('')}
const libSem=()=>S.sem==='ANNEE'?'Bilan annuel':'Semestre '+S.sem;
const semsOf=()=>S.data?S.data.semestres.map(s=>s.code):[];
const matsSem=()=>!S.data?[]:(S.sem==='ANNEE'?S.data.matieres:S.data.matieres.filter(m=>m.semestre===S.sem));
const uesSem=()=>!S.data?[]:(S.sem==='ANNEE'?S.data.ues:S.data.ues.filter(u=>u.semestre===S.sem));
function groupes(){ // [{ue|null, ms}] dans l'ordre semestre > UE
  const d=S.data,out=[];const ms=matsSem();
  uesSem().forEach(u=>out.push({ue:u,ms:ms.filter(m=>m.ue===u.code)}));
  const hors=ms.filter(m=>!uesSem().some(u=>u.code===m.ue));if(hors.length)out.push({ue:null,ms:hors});return out}
const badge=d=>`<span class="badge b-${d}">${d}</span>`;
const empty=t=>`<div class="empty">${t}</div>`;

/* ---------- onglets : construction + mise à jour ---------- */
const V={};
function renderAll(){renderHeader();
  if(!S.data&&S.tab!=='cls'){S.built={};$('#view').innerHTML=empty('Aucune classe ouverte. Choisissez-en une dans l\'onglet « Mes classes ».');return}
  if(S.built.tab!==S.tab||S.built.classe!==S.classe){V[S.tab].build();S.built={tab:S.tab,classe:S.classe}}V[S.tab].update()}
function showTab(t){S.tab=t;localStorage.setItem('gp_tab',t);S.built={};renderAll()}

/* --- Mes classes : la bibliothèque des classes enregistrées --- */
V.cls={build(){$('#view').innerHTML=`<div class="cardhead"><h3>Mes classes enregistrées</h3><div style="display:flex;gap:8px"><button class="btn" id="cDemo">Charger une classe de démonstration</button><button class="btn primary" id="cNew">＋ Nouvelle classe</button></div></div>
 <div class="clsgrid" id="cGrid"></div>
 <p class="muted">Toutes vos classes sont enregistrées de façon permanente. Une classe n'est chargée que lorsque vous cliquez sur « Ouvrir » : les autres restent simplement stockées.</p>`;
 $('#cNew').onclick=()=>nouvelleClasse();
 $('#cDemo').onclick=()=>act(async()=>{await api('POST','/api/demo');await loadClasses();await ouvrirClasse('L1-DEMO');toast('Classe de démonstration chargée.')})},
 update(){const g=$('#cGrid');
  g.innerHTML=S.resume.map(c=>`<div class="clscard ${c.nom===S.classe?'on':''}"><h4>${esc(c.nom)}</h4>
   <div class="nums"><span class="chip">${c.nb_etudiants} étudiant(s)</span><span class="chip">${c.nb_semestres} semestre(s)</span><span class="chip">${c.nb_ues} UE</span><span class="chip">${c.nb_matieres} matière(s)</span><span class="chip">${c.nb_notes} fiche(s) de notes</span></div>
   <div class="row"><button class="btn primary" data-open="${esc(c.nom)}">${c.nom===S.classe?'Ouverte ✓':'Ouvrir'}</button>
   <button class="btn" data-dup="${esc(c.nom)}" title="Nouvelle classe avec les mêmes semestres, UE et matières">Dupliquer</button>
   <button class="btn ghost danger" data-delcls="${esc(c.nom)}">✕</button></div></div>`).join('')||empty('Aucune classe pour le moment. Cliquez sur « Nouvelle classe » pour commencer.')}};

/* --- Tableau de bord --- */
function donut(parts,centre,sous){const tot=parts.reduce((a,p)=>a+p.v,0)||1,R=42,C=2*Math.PI*R;let off=0;
  let s=`<svg viewBox="0 0 120 120" class="donut"><circle cx="60" cy="60" r="${R}" fill="none" stroke="#edf1f7" stroke-width="16"/>`;
  parts.forEach(p=>{if(!p.v)return;const l=C*p.v/tot;s+=`<circle cx="60" cy="60" r="${R}" fill="none" stroke="${p.c}" stroke-width="16" stroke-dasharray="${l} ${C-l}" stroke-dashoffset="${-off}" transform="rotate(-90 60 60)"/>`;off+=l});
  return s+`<text x="60" y="62" text-anchor="middle" class="dn">${centre}</text><text x="60" y="76" text-anchor="middle" class="dl">${sous}</text></svg>`}
V.dash={build(){$('#view').innerHTML='<div id="dash"></div>'},update(){
  const d=S.data,el=$('#dash');if(!d){el.innerHTML=empty('Ouvrez une classe dans « Mes classes ».');return}
  const st=d.stats;let h=`<h3>${esc(d.nom)} - ${libSem()}</h3>`;
  if(!matsSem().length)h+='<div class="warnmsg">Aucune matière dans cette sélection : ajoutez-en dans l\'onglet « Semestres, UE et matières ».</div>';
  h+=`<div class="cards">
  <div class="kpi"><b>${st.effectif}</b><span>Effectif (${st.evalues} évalués)</span></div>
  <div class="kpi ok"><b>${st.admis}</b><span>Admis</span></div><div class="kpi warn"><b>${st.rattrapage}</b><span>Rattrapage</span></div>
  <div class="kpi ko"><b>${st.ajourne}</b><span>Ajournés</span></div>
  <div class="kpi"><b>${st.evalues?fmt(st.taux,1)+' %':'-'}</b><span>Taux de réussite</span></div>
  <div class="kpi"><b>${fmt(st.moyenne)||'-'}</b><span>Moyenne de la classe</span></div>
  <div class="kpi"><b>${fa(st.credits)||'-'}</b><span>Crédits (${libSem()})</span></div>
  <div class="kpi"><b>${st.complets} / ${st.evalues}</b><span>Crédits complets</span></div></div><div class="dash">`;
  h+=`<div class="card"><h3>Décisions</h3><div class="donutbox">${donut([{v:st.admis,c:COUL.Admis},{v:st.rattrapage,c:COUL.Rattrapage},{v:st.ajourne,c:COUL.Ajourné},{v:st.incomplet,c:COUL.Incomplet}],st.effectif,'étudiants')}
   <div class="leg">${['Admis:admis','Rattrapage:rattrapage','Ajourné:ajourne','Incomplet:incomplet'].map(x=>{const [n,k]=x.split(':');return `<div><i style="background:${COUL[n]}"></i>${n} : <b>${st[k]}</b></div>`}).join('')}</div></div></div>`;
  const top=d.resultats.filter(r=>r.moyenne!=null).slice(0,3);
  h+=`<div class="card"><h3>Podium</h3>${top.length?`<div class="podium">${[1,0,2].filter(i=>top[i]).map(i=>`<div class="pod p${i+1}"><b>${i+1}</b>${esc(top[i].prenom)}<br>${esc(top[i].nom)}<br>${fmt(top[i].moyenne)}</div>`).join('')}</div>`:empty('Pas encore de classement.')}</div>`;
  h+=`<div class="card"><h3>Validation des UE</h3>${st.ues.length?st.ues.map(u=>{const p=u.evalues?100*u.validees/u.evalues:0;return `<div class="bar" style="grid-template-columns:200px 1fr 70px"><span title="${esc(u.intitule)}">${esc(u.code)} (${u.semestre}, ${fa(u.credits)} cr.)</span><div class="t"><i style="width:${p}%;background:var(--ok)"></i></div><b>${u.validees}/${u.evalues}</b></div>`}).join(''):empty('Aucune UE.')}</div>`;
  const ev=d.resultats.filter(r=>r.moyenne!=null);
  h+=`<div class="card" style="grid-column:1/-1"><h3>Moyennes des étudiants</h3>${ev.length?ev.map(r=>`<div class="bar"><span>${r.rang}. ${esc(r.prenom)} ${esc(r.nom)}</span><div class="t"><i style="width:${r.moyenne*5}%;background:${COUL[r.decision]}"></i><u></u></div><b>${fmt(r.moyenne)}</b></div>`).join(''):empty('Les moyennes apparaîtront quand les notes seront saisies.')}</div></div>`;
  el.innerHTML=h}};

/* --- Étudiants --- */
V.etu={build(){$('#view').innerHTML=`<div class="grid2"><section class="card"><h3>Fiche étudiant</h3>
 <label class="l">Matricule</label><input id="eMat"><label class="l">Nom</label><input id="eNom"><label class="l">Prénom</label><input id="ePre">
 <label class="l">Classe</label><select id="eCls"></select>
 <div class="row"><button class="btn primary" id="eAdd">Ajouter</button><button class="btn" id="eMod">Modifier</button><button class="btn ghost" id="eClr">Vider</button></div></section>
 <section class="card"><div class="cardhead"><h3>Étudiants <span class="muted" id="eCount"></span></h3><input id="eSearch" placeholder="Rechercher…" style="max-width:220px"></div>
 <div class="tablewrap"><table id="eTable"></table></div></section></div>`;
 $('#eAdd').onclick=()=>act(async()=>{applyData(await api('POST','/api/etudiant?'+qs(),{matricule:$('#eMat').value,nom:$('#eNom').value,prenom:$('#ePre').value,classe:$('#eCls').value}),true);
   ['#eMat','#eNom','#ePre'].forEach(s=>$(s).value='');toast('Étudiant enregistré.')});
 $('#eMod').onclick=()=>act(async()=>{applyData(await api('PUT','/api/etudiant?'+qs(),{matricule:$('#eMat').value,nom:$('#eNom').value,prenom:$('#ePre').value}),true);toast('Fiche mise à jour.')});
 $('#eClr').onclick=()=>['#eMat','#eNom','#ePre'].forEach(s=>$(s).value='');
 $('#eSearch').oninput=()=>V.etu.update()},
 update(){const d=S.data;if(!d)return;setOptions($('#eCls'),S.classes.map(c=>[c,c]),$('#eCls').value||S.classe);
  const f=$('#eSearch').value.toLowerCase();const l=d.etudiants.filter(e=>(e.matricule+e.nom+e.prenom).toLowerCase().includes(f));
  $('#eCount').textContent='('+d.etudiants.length+')';
  $('#eTable').innerHTML=`<thead><tr><th>Matricule</th><th class="l">Nom</th><th class="l">Prénom</th><th>Classe</th><th></th></tr></thead><tbody>`+
   (l.map(e=>`<tr class="clic" data-mat="${esc(e.matricule)}"><td>${esc(e.matricule)}</td><td class="l">${esc(e.nom)}</td><td class="l">${esc(e.prenom)}</td><td>${esc(e.classe)}</td><td><button class="btn ghost danger" data-del="${esc(e.matricule)}">✕</button></td></tr>`).join('')||`<tr><td colspan="5">${empty('Aucun étudiant.')}</td></tr>`)+'</tbody>'}};

/* --- Semestres, UE, matières --- */
V.mat={build(){$('#view').innerHTML=`<div class="dash" style="grid-template-columns:repeat(auto-fit,minmax(300px,1fr))">
 <section class="card"><h3>1. Semestres</h3><div id="semList"></div>
  <label class="l">Code</label><input id="sCode" placeholder="S3"><label class="l">Intitulé</label><input id="sInt" placeholder="Semestre 3">
  <div class="row"><button class="btn primary" id="sAdd">Ajouter</button><button class="btn" id="sMod">Renommer</button></div></section>
 <section class="card"><h3>2. Unités d'enseignement (UE)</h3><div class="ues" id="ueList"></div>
  <label class="l">Code</label><input id="uCode" placeholder="UE11"><label class="l">Intitulé</label><input id="uInt">
  <label class="l">Semestre</label><select id="uSem"></select>
  <div class="row"><button class="btn primary" id="uAdd">Ajouter</button><button class="btn" id="uMod">Modifier</button><button class="btn ghost danger" id="uDel">Supprimer</button></div></section>
 <section class="card"><h3>3. Matières</h3>
  <label class="l">Code</label><input id="mCode"><label class="l">Intitulé</label><input id="mInt">
  <div style="display:flex;gap:8px"><div><label class="l">Coefficient</label><input id="mCoef"></div><div><label class="l">Crédits</label><input id="mCred" placeholder="= coef"></div></div>
  <label class="l">UE</label><select id="mUe"></select><label class="l">Semestre (si pas d'UE)</label><select id="mSem"></select>
  <div class="row"><button class="btn primary" id="mAdd">Ajouter</button><button class="btn" id="mMod">Modifier</button></div></section></div>
 <h4>Toutes les matières</h4><div class="tablewrap"><table id="mTable"></table></div>
 <p class="muted">Moyenne d'une matière = Devoir 30 % + TP 20 % + Examen 50 %. Moyenne d'UE et de semestre = moyenne pondérée par les coefficients.
 Matière ou UE validée (moyenne ≥ 10) = crédits acquis ; un étudiant Admis valide tous les crédits par compensation.</p>`;
 const cl=S.classe;
 $('#sAdd').onclick=()=>act(async()=>{applyData(await api('POST','/api/semestre?'+qs(),{classe:cl,code:$('#sCode').value,intitule:$('#sInt').value}),true);$('#sCode').value=$('#sInt').value='';toast('Semestre ajouté.')});
 $('#sMod').onclick=()=>act(async()=>{applyData(await api('PUT','/api/semestre?'+qs(),{classe:cl,code:$('#sCode').value,intitule:$('#sInt').value}),true);toast('Semestre renommé.')});
 $('#uAdd').onclick=()=>act(async()=>{applyData(await api('POST','/api/ue?'+qs(),{classe:cl,code:$('#uCode').value,intitule:$('#uInt').value,semestre:$('#uSem').value}),true);toast('UE ajoutée.')});
 $('#uMod').onclick=()=>act(async()=>{applyData(await api('PUT','/api/ue?'+qs(),{classe:cl,code:$('#uCode').value,intitule:$('#uInt').value,semestre:$('#uSem').value}),true);toast('UE modifiée.')});
 $('#uDel').onclick=()=>act(async()=>{const c=$('#uCode').value.trim();if(!c||!confirm('Supprimer l\'UE '+c+' ? Ses matières seront conservées (hors UE).'))return;
   applyData(await api('DELETE',`/api/ue?${qs()}&code=${encodeURIComponent(c)}`),true);toast('UE supprimée.')});
 const mb=()=>({classe:cl,code:$('#mCode').value,intitule:$('#mInt').value,coefficient:$('#mCoef').value,credits:$('#mCred').value,ue:$('#mUe').value,semestre:$('#mSem').value});
 $('#mAdd').onclick=()=>act(async()=>{applyData(await api('POST','/api/matiere?'+qs(),mb()),true);['#mCode','#mInt','#mCoef','#mCred'].forEach(s=>$(s).value='');toast('Matière ajoutée.')});
 $('#mMod').onclick=()=>act(async()=>{applyData(await api('PUT','/api/matiere?'+qs(),mb()),true);toast('Matière modifiée : tout est recalculé.')});
 $('#mUe').onchange=()=>{const u=S.data.ues.find(x=>x.code===$('#mUe').value);if(u)$('#mSem').value=u.semestre;$('#mSem').disabled=!!u};},
 update(){const d=S.data;if(!d)return;
  $('#semList').innerHTML=`<div class="ues">`+d.semestres.map(s=>`<div class="uebox" data-sem="${esc(s.code)}"><b>${esc(s.code)}</b> - ${esc(s.intitule)}<br><span class="muted">${s.nb_matieres} matière(s) · ${fa(s.credits)} crédits</span> <button class="btn ghost danger" style="float:right;padding:0 8px" data-delsem="${esc(s.code)}">✕</button></div>`).join('')+'</div>';
  $('#ueList').innerHTML=d.ues.map(u=>`<div class="uebox" data-ue="${esc(u.code)}"><b>${esc(u.code)}</b> - ${esc(u.intitule)} <span class="chip">${esc(u.semestre)}</span><br><span class="muted">${u.nb} matière(s) · coef ${fa(u.coef)} · ${fa(u.credits)} crédits</span></div>`).join('')||empty('Aucune UE.');
  const so=d.semestres.map(s=>[s.code,s.code]);setOptions($('#uSem'),so,$('#uSem').value||d.semestres[0]&&d.semestres[0].code);
  setOptions($('#mSem'),so,$('#mSem').value||d.semestres[0]&&d.semestres[0].code);
  setOptions($('#mUe'),[['','— Aucune —'],...d.ues.map(u=>[u.code,`${u.code} (${u.semestre}) ${u.intitule}`])],$('#mUe').value);
  $('#mSem').disabled=!!$('#mUe').value;
  $('#mTable').innerHTML=`<thead><tr><th>Code</th><th class="l">Intitulé</th><th>UE</th><th>Semestre</th><th>Coef.</th><th>Crédits</th><th></th></tr></thead><tbody>`+
   (d.matieres.map(m=>`<tr class="clic" data-mcode="${esc(m.code)}"><td>${esc(m.code)}</td><td class="l">${esc(m.intitule)}</td><td>${esc(m.ue)||'-'}</td><td>${esc(m.semestre)}</td><td>${fa(m.coefficient)}</td><td>${fa(m.credits)}</td><td><button class="btn ghost danger" data-delm="${esc(m.code)}">✕</button></td></tr>`).join('')||`<tr><td colspan="7">${empty('Aucune matière.')}</td></tr>`)+'</tbody>'}};

/* --- Saisie des notes : une cellule = une écriture --- */
V.notes={build(){S.sigNotes='';$('#view').innerHTML=`<div class="cardhead"><div style="display:flex;gap:8px;align-items:center;flex:1"><b>Matière :</b><select id="nSel" style="max-width:520px"></select></div>
 <span class="muted">Devoir 30 % · TP 20 % · Examen 50 % — Entrée / ↑ ↓ pour naviguer — enregistrement automatique</span></div>
 <div class="muted" id="nWho" style="margin-bottom:6px"></div><div class="tablewrap"><table id="nTable"></table></div>
 <p class="muted">Plusieurs personnes peuvent saisir en même temps : chaque case est enregistrée séparément. Une case qui s'illumine vient d'être modifiée par quelqu'un d'autre.</p>`;
 $('#nSel').onchange=()=>{S.matNotes=$('#nSel').value;V.notes.update()};
 const t=$('#nTable');
 t.addEventListener('change',e=>{if(e.target.classList.contains('cell'))saveNote(e.target)});
 t.addEventListener('focusin',e=>{if(e.target.classList.contains('cell'))e.target.select()});
 t.addEventListener('keydown',e=>{const i=e.target;if(!i.classList||!i.classList.contains('cell'))return;
   if(e.key==='Escape'){i.value=i.dataset.orig;i.blur();return}
   const k=e.key==='Enter'||e.key==='ArrowDown'?1:e.key==='ArrowUp'?-1:0;if(!k)return;e.preventDefault();
   const col=[...t.querySelectorAll(`input.cell[data-t="${i.dataset.t}"]`)];const n=col[col.indexOf(i)+k];i.dispatchEvent(new Event('change',{bubbles:true}));if(n){n.focus()}else i.blur()})},
 update(){const d=S.data;if(!d)return;const ms=matsSem();
  setOptions($('#nSel'),ms.map(m=>[m.code,`${m.code} - ${m.intitule} (${m.semestre}${m.ue?' · '+m.ue:''}, coef ${fa(m.coefficient)}, ${fa(m.credits)} cr.)`]),ms.some(m=>m.code===S.matNotes)?S.matNotes:undefined);
  S.matNotes=$('#nSel').value||'';const code=S.matNotes;const t=$('#nTable');
  if(!ms.length){t.innerHTML=`<tbody><tr><td>${empty('Aucune matière dans cette sélection : ajoutez-en d\'abord (onglet « Semestres, UE et matières »).')}</td></tr></tbody>`;S.sigNotes='';return}
  if(!d.etudiants.length){t.innerHTML=`<tbody><tr><td>${empty('Aucun étudiant : inscrivez-en d\'abord (onglet « Étudiants »).')}</td></tr></tbody>`;S.sigNotes='';return}
  const sig=d.nom+'|'+code+'|'+d.etudiants.map(e=>e.matricule).join(',');
  if(sig!==S.sigNotes){S.sigNotes=sig;
   t.innerHTML=`<thead><tr><th>Matricule</th><th class="l">Nom</th><th class="l">Prénom</th><th>Devoir /20</th><th>TP /20</th><th>Examen /20</th><th>Moyenne</th><th>Validée</th><th>Modifié par</th></tr></thead><tbody>`+
   d.etudiants.map(e=>`<tr data-m="${esc(e.matricule)}"><td>${esc(e.matricule)}</td><td class="l">${esc(e.nom)}</td><td class="l">${esc(e.prenom)}</td>`+
    ['devoir','tp','examen'].map(ty=>`<td><input class="cell" inputmode="decimal" data-m="${esc(e.matricule)}" data-c="${esc(code)}" data-t="${ty}"></td>`).join('')+
    `<td class="moy"></td><td class="val"></td><td class="par muted"></td></tr>`).join('')+'</tbody>'}
  d.etudiants.forEach(e=>{const tr=t.querySelector(`tr[data-m="${CSS.escape(e.matricule)}"]`);if(!tr)return;
   const n=d.notes[e.matricule+'|'+code]||{};
   ['devoir','tp','examen'].forEach(ty=>{const i=tr.querySelector(`input[data-t="${ty}"]`);const nv=fmt(n[ty]);
     if(document.activeElement===i&&i.value!==i.dataset.orig)return;           // ne jamais écraser une saisie en cours
     if(i.dataset.orig!==undefined&&i.dataset.orig!==nv&&document.activeElement!==i&&!i.classList.contains('saving')&&n.par&&n.par!==S.user)i.classList.add('flash');
     i.value=nv;i.dataset.orig=nv;if(i.classList.contains('flash'))setTimeout(()=>i.classList.remove('flash'),2300)});
   tr.querySelector('.moy').innerHTML=n.moyenne==null?'':`<b class="${n.moyenne<10?'low':'good'}">${fmt(n.moyenne)}</b>`;
   tr.querySelector('.val').textContent=n.moyenne==null?'':(n.validee?'Oui':'Non');
   tr.querySelector('.par').textContent=n.par?`${n.par} · ${n.maj}`:''})}};
async function saveNote(i){const raw=i.value.trim();if(raw===i.dataset.orig)return;i.classList.remove('bad','saved');i.classList.add('saving');
  try{const d=await api('PUT','/api/note?'+qs(),{classe:S.classe,matricule:i.dataset.m,code:i.dataset.c,type:i.dataset.t,valeur:raw});
    i.classList.remove('saving');i.classList.add('saved');setTimeout(()=>i.classList.remove('saved'),900);applyData(d,true);
  }catch(e){i.classList.remove('saving');i.classList.add('bad');toast(e.message,true);i.value=i.dataset.orig}}

/* --- Résultats --- */
V.res={build(){$('#view').innerHTML=`<div class="cardhead"><h3 id="rTitre"></h3><div style="display:flex;gap:8px" class="noprint"><a class="btn" id="rCsv">⬇ Exporter en CSV</a><button class="btn gold" onclick="showTab('delib')">Délibération générale</button></div></div>
 <div class="tablewrap"><table id="rTable"></table></div><p class="muted">Cliquez sur un étudiant pour ouvrir son relevé de notes. * = crédits obtenus par compensation.</p>`},
 update(){const d=S.data;if(!d)return;$('#rTitre').textContent=`Résultats - ${d.nom} - ${libSem()}`;$('#rCsv').href=`/api/export.csv?${qs()}`;
  const tot=d.stats.credits;const ann=S.sem==='ANNEE';let h1='',h2='',cols=0;
  if(!ann){groupes().forEach(g=>{const n=g.ms.length+(g.ue?1:0);h1+=`<th class="ue" colspan="${n}" title="${esc(g.ue?g.ue.intitule:'')}">${esc(g.ue?g.ue.code:'Hors UE')}</th>`;
    h2+=g.ms.map(m=>`<th class="sub" title="${esc(m.intitule)}">${esc(m.code)}</th>`).join('')+(g.ue?'<th class="sub">Moy. UE</th>':'')})}
  else{h1=`<th class="ue" colspan="${d.semestres.length}">Moyennes par semestre</th>`;h2=d.semestres.map(s=>`<th class="sub">${esc(s.code)}</th>`).join('')}
  let rows='';d.resultats.forEach(r=>{let cells='';
   if(!ann)groupes().forEach(g=>{cells+=g.ms.map(m=>{const v=r.moyennes[m.code];return `<td class="${v!=null&&v<10?'low':''}">${fmt(v)}</td>`}).join('');
     if(g.ue){const v=r.ue_moyennes[g.ue.code];cells+=`<td class="${v==null?'':(r.ue_validees.includes(g.ue.code)?'ueval':'uenon')}">${fmt(v)}</td>`}});
   else cells=d.semestres.map(s=>{const v=r.moy_semestres[s.code];return `<td class="${v!=null&&v<10?'low':''}">${fmt(v)}</td>`}).join('');
   rows+=`<tr class="clic d-${r.decision}" data-rel="${esc(r.matricule)}"><td><b>${r.rang||'-'}</b></td><td>${esc(r.matricule)}</td><td class="l">${esc(r.nom)}</td><td class="l">${esc(r.prenom)}</td>${cells}<td><b>${r.moyenne!=null?fmt(r.moyenne):'-'}</b></td><td>${fa(r.credits)}/${fa(tot)}${r.compense?' *':''}</td><td>${badge(r.decision)}</td></tr>`});
  $('#rTable').innerHTML=`<thead><tr><th rowspan="2">Rang</th><th rowspan="2">Matricule</th><th rowspan="2" class="l">Nom</th><th rowspan="2" class="l">Prénom</th>${h1}<th rowspan="2">${ann?'Moy. annuelle':'Moyenne /20'}</th><th rowspan="2">Crédits</th><th rowspan="2">Décision</th></tr><tr>${h2}</tr></thead><tbody>${rows||`<tr><td colspan="9">${empty('Aucun étudiant.')}</td></tr>`}</tbody>`}};
async function ouvrirReleve(mat){await act(async()=>{const r=await api('GET',`/api/releve?${qs()}&matricule=${encodeURIComponent(mat)}`);
  const sm=r.resume;let h=`<div class="noprint" style="float:right"><button class="btn" onclick="window.print()">🖨 Imprimer</button> <button class="btn primary" onclick="closeModal()">Fermer</button></div>
  <h3 style="text-align:center;font-size:20px">RELEVÉ DE NOTES - ${esc(r.titre)}</h3><p style="text-align:center"><b>${esc(r.nom_complet)}</b> | Matricule : ${esc(r.matricule)} | Classe : ${esc(r.classe)}</p>`;
  r.semestres.forEach(s=>{h+=`<h4>${esc(s.titre)} - moyenne ${s.moyenne!=null?fmt(s.moyenne):'incomplète'}${s.rang?' · rang '+s.rang+'/'+s.nb:''} · ${fa(s.credits)}/${fa(s.total_credits)} crédits ${badge(s.decision)}</h4>
   <div class="tablewrap"><table><thead><tr><th class="l">Matière</th><th>Coef.</th><th>Crédits</th><th>Devoir</th><th>TP</th><th>Examen</th><th>Moyenne</th><th>Moy. × coef.</th><th>Crédits acquis</th></tr></thead><tbody>`+
   s.groupes.map(g=>`<tr><td class="l ${g.code?(g.validee?'ueval':'uenon'):''}" colspan="9" style="text-align:left"><b>${esc(g.code)||'Hors UE'}</b> ${esc(g.code?g.intitule:'')} ${g.code?`- moyenne UE : <b>${g.moyenne!=null?fmt(g.moyenne):'-'}</b> ${g.moyenne!=null?(g.validee?'(validée)':'(non validée)'):''} - ${fa(g.credits)} crédits`:''}</td></tr>`+
    g.lignes.map(l=>`<tr><td class="l">${esc(l.code)} - ${esc(l.intitule)}</td><td>${fa(l.coef)}</td><td>${fa(l.credits)}</td><td>${fmt(l.devoir)}</td><td>${fmt(l.tp)}</td><td>${fmt(l.examen)}</td><td class="${l.moyenne!=null&&l.moyenne<10?'low':''}">${fmt(l.moyenne)}</td><td>${fmt(l.points)}</td><td>${fa(l.acquis)}</td></tr>`).join('')).join('')+'</tbody></table></div>'});
  h+=`<div class="recap">${sm.moyenne!=null?`${r.annuel?'Moyenne annuelle':'Moyenne'} : ${fmt(sm.moyenne)} / 20 · Rang : ${sm.rang} / ${sm.nb} · Décision : ${sm.decision}<br>Crédits acquis : ${fa(sm.credits)} / ${fa(sm.total_credits)}${sm.compense?' (dont compensation)':''}`:'Dossier incomplet - notes manquantes en : '+esc(sm.manquantes.join(', '))}</div>`;
  modal(h)})}

/* --- Délibération --- */
V.delib={build(){$('#view').innerHTML=`<div class="cardhead"><h3 id="dTitre"></h3><div style="display:flex;gap:8px" class="noprint"><button class="btn" id="dPrint">🖨 Imprimer</button><button class="btn primary" id="dDl">⬇ Enregistrer le PV (.txt)</button></div></div><pre class="pv" id="dPv"></pre>`;
  $('#dPrint').onclick=()=>window.print();
  $('#dDl').onclick=()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([S.pv||''],{type:'text/plain;charset=utf-8'}));a.download=`PV_${S.classe}_${S.sem}.txt`;a.click()}},
 async update(){const d=S.data;if(!d)return;$('#dTitre').textContent=`Procès-verbal - ${libSem()}`;
  const key=S.version+'|'+S.sem+'|'+S.classe;if(S.pvKey===key)return;S.pvKey=key;
  try{S.pv=await api('GET','/api/pv?'+qs());$('#dPv').textContent=S.pv}catch(e){$('#dPv').textContent=e.message}}};

/* ---------- événements globaux ---------- */
document.addEventListener('click',e=>{const t=e.target;
  if(t.dataset.t){showTab(t.dataset.t);return}
  if(t.dataset.open){ouvrirClasse(t.dataset.open);return}
  if(t.dataset.dup){nouvelleClasse(t.dataset.dup);return}
  if(t.dataset.delcls){if(confirm('Supprimer définitivement la classe « '+t.dataset.delcls+' » avec ses étudiants, matières et notes ?'))act(async()=>{await api('DELETE','/api/classe?nom='+encodeURIComponent(t.dataset.delcls));if(S.classe===t.dataset.delcls){S.classe='';S.data=null}await refresh();toast('Classe supprimée.')});return}
  if(t.dataset.del){e.stopPropagation();if(confirm('Supprimer l\'étudiant '+t.dataset.del+' et toutes ses notes ?'))act(async()=>{applyData(await api('DELETE',`/api/etudiant?${qs()}&matricule=${encodeURIComponent(t.dataset.del)}`),true);toast('Étudiant supprimé.')});return}
  if(t.dataset.delm){e.stopPropagation();if(confirm('Supprimer la matière '+t.dataset.delm+' et toutes ses notes ?'))act(async()=>{applyData(await api('DELETE',`/api/matiere?${qs()}&code=${encodeURIComponent(t.dataset.delm)}`),true);toast('Matière supprimée.')});return}
  if(t.dataset.delsem){e.stopPropagation();if(confirm('Supprimer le semestre '+t.dataset.delsem+' avec ses UE, matières et notes ?'))act(async()=>{S.sem='ANNEE';applyData(await api('DELETE',`/api/semestre?${qs()}&code=${encodeURIComponent(t.dataset.delsem)}`),true);toast('Semestre supprimé.')});return}
  let r;
  if(r=t.closest('tr[data-mat]')){const e2=S.data.etudiants.find(x=>x.matricule===r.dataset.mat);if(e2){$('#eMat').value=e2.matricule;$('#eNom').value=e2.nom;$('#ePre').value=e2.prenom;$('#eCls').value=e2.classe}return}
  if(r=t.closest('tr[data-mcode]')){const m=S.data.matieres.find(x=>x.code===r.dataset.mcode);if(m){$('#mCode').value=m.code;$('#mInt').value=m.intitule;$('#mCoef').value=fa(m.coefficient);$('#mCred').value=fa(m.credits);$('#mUe').value=m.ue;$('#mSem').value=m.semestre;$('#mSem').disabled=!!m.ue}return}
  if(r=t.closest('[data-ue]')){const u=S.data.ues.find(x=>x.code===r.dataset.ue);if(u){$('#uCode').value=u.code;$('#uInt').value=u.intitule;$('#uSem').value=u.semestre}return}
  if(r=t.closest('[data-sem]')){const s=S.data.semestres.find(x=>x.code===r.dataset.sem);if(s){$('#sCode').value=s.code;$('#sInt').value=s.intitule}return}
  if(r=t.closest('tr[data-rel]'))ouvrirReleve(r.dataset.rel)});
$('#selClasse').onchange=e=>{if(e.target.value)ouvrirClasse(e.target.value);else{S.classe='';S.data=null;showTab('cls')}};
$('#selSem').onchange=async e=>{S.sem=e.target.value;localStorage.setItem('gp_sem',S.sem);S.pvKey='';S.sigNotes='';await act(loadData)};
function nouvelleClasse(modele){modele=modele||'';
  modal(`<h3>${modele?'Dupliquer « '+esc(modele)+' »':'Nouvelle classe'}</h3><label class="l">Nom de la classe</label><input id="ncNom" placeholder="Ex. L1-INFO-2027">
  ${modele?`<p class="muted">Les semestres, UE et matières de « ${esc(modele)} » seront copiés (pas les étudiants ni les notes).</p>`:
   (S.classe?`<label class="l" style="display:flex;gap:8px;align-items:center"><input type="checkbox" id="ncCopy" style="width:auto"> Copier les semestres, UE et matières de « ${esc(S.classe)} »</label>`:'')}
  <div class="row"><button class="btn primary" id="ncOk" data-modele="${esc(modele)}">Créer</button><button class="btn" onclick="closeModal()">Annuler</button></div>`,'small');
  setTimeout(()=>{const i=$('#ncNom');if(i){i.focus();i.onkeydown=e=>{if(e.key==='Enter')$('#ncOk').click()}}},50)}
document.addEventListener('click',e=>{if(e.target.id==='ncOk')act(async()=>{const nom=$('#ncNom').value.trim();
  const cp=e.target.dataset.modele||($('#ncCopy')&&$('#ncCopy').checked?S.classe:'');
  await api('POST','/api/classe',{nom,copier_de:cp});closeModal();await loadClasses();await ouvrirClasse(nom);toast('Classe créée et ouverte.');if(!cp)showTab('mat')})});
$('#bNew').onclick=()=>nouvelleClasse();
$('#bDel').onclick=()=>{if(S.classe&&confirm(`Supprimer la classe « ${S.classe} » et toutes ses données ?`))act(async()=>{await api('DELETE','/api/classe?nom='+encodeURIComponent(S.classe));S.classe='';S.data=null;await refresh();toast('Classe supprimée.')})};
function demander(){modal(`<h3>Votre nom</h3><p class="muted">Il apparaît pour les autres utilisateurs connectés et sur les notes que vous saisissez.</p><input id="uNom" maxlength="30" value="${esc(S.user)}" placeholder="Ex. Awa Diop"><div class="row"><button class="btn primary" id="uOk">Valider</button></div>`,'small');
  const ok=()=>{S.user=$('#uNom').value.trim()||('Utilisateur-'+rid().slice(0,3));localStorage.setItem('gp_user',S.user);closeModal();renderHeader()};
  $('#uOk').onclick=ok;$('#uNom').onkeydown=e=>{if(e.key==='Enter')ok()};setTimeout(()=>$('#uNom').focus(),50)}
$('#bUser').onclick=demander;

(async function init(){
  if(!S.user)demander();
  await act(refresh);poll()})();
</script></body></html>
"""




def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", 8000))
    init_db()
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.request_queue_size = 128
    ThreadingHTTPServer.allow_reuse_address = False      # un port occupé doit être DÉTECTÉ, pas ignoré
    serveur, demande = None, port
    for essai in range(demande, demande + 30):           # port occupé -> on essaie le suivant
        try:
            serveur = ThreadingHTTPServer(("0.0.0.0", essai), Handler)
            port = essai
            break
        except OSError:
            continue
    if serveur is None:
        print(f"ERREUR : impossible d'ouvrir un port entre {demande} et {demande + 29}.")
        return
    print("=" * 66)
    print(" GESTION PÉDAGOGIQUE - serveur multi-utilisateurs démarré")
    print(f"  Version : {VERSION_APP}")
    print(f"  Fichier exécuté : {os.path.abspath(__file__)}")
    if port != demande:
        print("")
        print(f"  !! Le port {demande} est DÉJÀ UTILISÉ : une ANCIENNE version tourne encore.")
        print(f"  !! La nouvelle version utilise donc le port {port}.")
        print(f"  !! Ouvrez  http://localhost:{port}  (et fermez l'ancien onglet :{demande}).")
        print("")
    print(f"  Cet ordinateur : http://localhost:{port}")
    ip = adresse_reseau()
    if ip:
        print(f"  Réseau (autres utilisateurs) : http://{ip}:{port}")
    print(f"  Base de données : {os.path.abspath(DB_PATH)}")
    print("  Ctrl+C pour arrêter.")
    print("=" * 66)
    if not os.environ.get("GP_NO_BROWSER"):               # ouvre tout seul le bon onglet
        threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    try:
        serveur.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt du serveur.")


if __name__ == "__main__":
    main()
