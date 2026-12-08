# Gestion pédagogique : semestres, UE, crédits et délibérations

Application web **multi-utilisateurs** de gestion pédagogique, écrite en **Python** (bibliothèque standard uniquement) avec une base **SQLite**. Elle calcule les moyennes, les crédits, le classement et les décisions de délibération (Admis / Rattrapage / Ajourné) pour des classes organisées en **semestres**, **UE** (unités d'enseignement) et **matières**.

> Projet universitaire. UCAK, UFR des Métiers et Technologies, Département Informatique et Télécommunications.
> Version : `v3.1`

---

## 1. Fonctionnalités

| Domaine | Ce que fait l'application |
|---|---|
| **Classes** | Liste des classes enregistrées en permanence ; une classe n'est chargée que lorsqu'on clique sur « Ouvrir » ; création, duplication (semestres, UE et matières), suppression |
| **Structure LMD** | Classe → Semestres (S1, S2…) → UE → Matières, avec coefficients et crédits |
| **Étudiants** | Ajout, modification, suppression, recherche en direct |
| **Notes** | Devoir, TP, Examen ; saisie cellule par cellule avec enregistrement automatique |
| **Calculs** | Moyenne de matière, d'UE, de semestre et annuelle ; rang (les ex æquo partagent le même rang) |
| **Crédits** | Crédits acquis par matière, par UE, par semestre et par année, avec compensation |
| **Décisions** | Admis, Rattrapage, Ajourné, Incomplet |
| **Documents** | Relevé de notes imprimable, procès-verbal de délibération (par semestre ou annuel), export CSV |
| **Multi-utilisateurs** | Plusieurs personnes saisissent en même temps, mise à jour en direct, nom de l'auteur de chaque note |
| **Tableau de bord** | Indicateurs, graphique des décisions, podium, validation des UE, moyennes des étudiants |

---

## 2. Installation et lancement

**Prérequis** : Python 3.9 ou plus récent. Aucune bibliothèque à installer.

```bash
python DELIBERATION.py            # port 8000 par défaut
python DELIBERATION.py 9000       # autre port
```

Au démarrage, le terminal affiche la version, le fichier exécuté, les adresses et l'emplacement de la base :

```
 GESTION PÉDAGOGIQUE - serveur multi-utilisateurs démarré
  Version : v3.1 - classes stockees, ouvertes a la demande
  Cet ordinateur : http://localhost:8000
  Réseau (autres utilisateurs) : http://192.168.x.x:8000
  Base de données : .../gestion_pedagogique.db
```

- Le navigateur s'ouvre tout seul. Désactivable avec la variable d'environnement `GP_NO_BROWSER=1`.
- **Si le port est déjà pris** (ancienne version encore lancée), le programme prend automatiquement le port suivant et l'indique dans le terminal.
- Pour arrêter le serveur : `Ctrl+C`.

### Travailler à plusieurs
1. Une personne lance le programme (le serveur).
2. Les autres ouvrent, dans leur navigateur, l'adresse « Réseau » affichée (même Wi-Fi ou même réseau local).
3. Chacun saisit son nom à la première ouverture.

Le pare-feu Windows peut demander d'autoriser Python : acceptez pour les réseaux privés.

---

## 3. Règles de calcul

### Variables
- `D`, `T`, `E` : notes de devoir, de TP et d'examen (sur 20)
- `M` : moyenne d'une matière
- `c_i` : coefficient de la matière `i`
- `UE` : moyenne d'une unité d'enseignement
- `S` : moyenne d'un semestre
- `k_j` : crédits du semestre `j`

### Moyenne d'une matière

```
M = D × 30/100 + T × 20/100 + E × 50/100
```

Exemple : `D = 12`, `T = 14`, `E = 10`

```
M = 12 × 30/100 + 14 × 20/100 + 10 × 50/100 = 36/10 + 28/10 + 50/10 = 114/10 = 11,40
```

Si une note manque, la moyenne est calculée sur les poids des notes présentes.

### Moyenne d'une UE et d'un semestre

```
UE ou S = ( Σ M_i × c_i ) / ( Σ c_i )
```

Exemple : matière A (`M = 14`, `c = 4`) et matière B (`M = 6`, `c = 2`)

```
UE = (14 × 4 + 6 × 2) / (4 + 2) = 68/6 = 11,33
```

Une moyenne n'est calculée que si **toutes** les matières concernées ont au moins une note ; sinon le dossier est « Incomplet ».

### Moyenne annuelle

```
Moyenne annuelle = ( Σ S_j × k_j ) / ( Σ k_j )
```

### Crédits acquis

| Niveau | Règle |
|---|---|
| Matière | Moyenne ≥ 10 : ses crédits sont acquis |
| UE | Moyenne d'UE ≥ 10 : **tous** les crédits de l'UE sont acquis, même si une matière est en dessous de 10 |
| Semestre / année | Étudiant « Admis » : tous les crédits sont acquis (compensation) |

Dans l'exemple ci-dessus, l'UE vaut 11,33 : les crédits des deux matières sont acquis.

### Décisions

| Décision | Condition sur la moyenne |
|---|---|
| Admis | ≥ 10 |
| Rattrapage | ≥ 8 et < 10 |
| Ajourné | < 8 |
| Incomplet | notes manquantes |

### Paramètres modifiables (début du fichier)

```python
POIDS_NOTES = {"devoir": 0.30, "tp": 0.20, "examen": 0.50}
SEUIL_ADMIS = 10.0
SEUIL_RATTRAPAGE = 8.0
SEUIL_VALIDATION = 10.0     # validation d'une matière ou d'une UE
COMPENSATION = True         # False : pas de compensation globale
```

---

## 4. Utilisation

L'application s'ouvre sur l'onglet **Mes classes**.

| Onglet | Rôle |
|---|---|
| **Mes classes** | Voir toutes les classes enregistrées, ouvrir, dupliquer, supprimer, créer, charger la classe de démonstration |
| **Tableau de bord** | Vue d'ensemble de la classe ouverte et du semestre choisi |
| **Étudiants** | Gérer les fiches étudiants |
| **Semestres, UE et matières** | Définir la structure : 1) semestres, 2) UE, 3) matières |
| **Saisie des notes** | Choisir une matière, saisir devoir / TP / examen (Entrée ou ↑ ↓ pour naviguer, Échap pour annuler) |
| **Résultats** | Tableau classé ; clic sur un étudiant : relevé de notes ; export CSV |
| **Délibération** | Procès-verbal à imprimer ou à enregistrer en `.txt` |

Le sélecteur **Semestre** en haut permet de passer de S1 à S2 ou au **bilan annuel**.

**Ordre conseillé pour une nouvelle classe** : créer la classe → semestres → UE → matières → étudiants → notes.

---

## 5. Utilisation simultanée sans blocage

- Un seul serveur détient les données ; chaque utilisateur n'a besoin que d'un navigateur.
- **Une note = une cellule = une écriture indépendante** : deux personnes qui saisissent des notes différentes ne se gênent jamais.
- Base SQLite en **mode WAL** : les lectures ne bloquent pas les écritures ; chaque écriture est une courte transaction.
- Chaque navigateur interroge le serveur toutes les 1,5 s ; si les données ont changé, l'écran se met à jour sans écraser la case en cours de saisie. Une case modifiée par quelqu'un d'autre s'illumine.
- Si deux personnes modifient exactement la même case, la **dernière saisie l'emporte**, sans erreur.
- Test réalisé : 8 utilisateurs simultanés, 320 écritures en environ 2 secondes, aucune erreur.

---

## 6. Architecture

```
DELIBERATION.py
├── 1. Paramètres pédagogiques (poids, seuils, compensation)
├── 2. Outils (formats, lecture des notes)
├── 3. Classes métier : Etudiant, Semestre, UE, Matiere, Note, Classe, Deliberation
├── 4. Données de démonstration
├── 5. Base de données SQLite (mode WAL)
├── 6. Vue JSON d'une classe
├── 7. API (une fonction par action)
├── 8. Serveur HTTP (un thread par requête)
└── 9. Interface web (HTML + CSS + JavaScript intégrés, sans dépendance externe)
```

### Base de données
Le fichier `gestion_pedagogique.db` est créé **à côté du script**, quel que soit le dossier de lancement. On peut imposer un autre emplacement avec la variable d'environnement `GP_DB`.

| Table | Contenu |
|---|---|
| `classes` | Nom des classes |
| `semestres` | Semestres d'une classe |
| `etudiants` | Étudiants (matricule unique) |
| `ues` | UE rattachées à un semestre |
| `matieres` | Matières : coefficient, crédits, UE, semestre |
| `notes` | Devoir, TP, examen, auteur et heure de la dernière modification |
| `meta` | Numéro de version des données (sert à la mise à jour en direct) |

Une matière rattachée à une UE suit automatiquement le semestre de cette UE.

### API HTTP

| Méthode | Route | Rôle |
|---|---|---|
| GET | `/api/poll` | Version des données et utilisateurs connectés |
| GET | `/api/classes` | Liste légère des classes (nom et effectifs) |
| GET / POST / DELETE | `/api/classe` | Ouvrir, créer (avec copie possible), supprimer une classe |
| POST / PUT / DELETE | `/api/semestre` | Gérer les semestres |
| POST / PUT / DELETE | `/api/etudiant` | Gérer les étudiants |
| POST / PUT / DELETE | `/api/ue` | Gérer les UE |
| POST / PUT / DELETE | `/api/matiere` | Gérer les matières |
| PUT | `/api/note` | Enregistrer **une** note |
| GET | `/api/releve` | Relevé de notes d'un étudiant |
| GET | `/api/pv` | Procès-verbal en texte |
| GET | `/api/export.csv` | Export CSV |
| POST | `/api/demo` | Charger la classe de démonstration |

---

## 7. Classe de démonstration

Le bouton « Charger une classe de démonstration » crée **L1-DEMO** : 10 étudiants, 2 semestres, 6 UE, 10 matières, **60 crédits** et toutes les notes.

---

## 8. Limites connues

- **Pas d'authentification** : toute personne qui connaît l'adresse peut consulter et modifier les données. À n'utiliser que sur un réseau de confiance. Des comptes et des rôles (administrateur, enseignant, scolarité) restent à ajouter.
- Le serveur doit rester lancé sur l'ordinateur hôte ; pour un accès depuis internet, il faut l'héberger.
- Connexion en HTTP simple, sans chiffrement.
- Un seul serveur : pas de répartition de charge (largement suffisant pour une classe ou un département).

---

## 9. Dépôt GitHub

Fichier `.gitignore` conseillé, pour ne pas publier les données des étudiants :

```
*.db
*.db-wal
*.db-shm
__pycache__/
```

---

## 10. Auteur

**El hadji**. Licence 1 Informatique, Université Cheikh Ahmadoul Khadim (UCAK).
