# Dossiers d’appels d’offres

Recherchez des consultations logistiques et téléchargez leurs dossiers.

## Utiliser l’application

- Dans **Dossiers existants**, cliquez sur **Actualiser** pour extraire les archives ZIP et 7z et analyser les nouveaux dossiers avec Qwen. Le bouton **Ouvrir le dossier** ouvre le répertoire de la consultation dans le gestionnaire de fichiers Linux.
- Dans **Rechercher et télécharger**, saisissez des mots-clés séparés par des virgules, puis cliquez sur **Rechercher**. **Télécharger** et **Réessayer** ouvrent une fenêtre de suivi. Après un téléchargement réussi, **Dossiers existants** s’actualise automatiquement. En cas d’échec, la fenêtre indique la cause et propose d’ouvrir la consultation sur PLACE.

## Lancer l’application en local

Exécutez ces commandes depuis le dossier du projet sous Linux.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m playwright install chromium
uvicorn app:app --host 127.0.0.1 --port 8000
```

Ouvrez [l’application](http://127.0.0.1:8000) dans votre navigateur.

Lancez l’application depuis votre session graphique Linux pour ouvrir les dossiers avec le gestionnaire de fichiers.

L’extraction des archives 7z utilise la bibliothèque système `libarchive`.

L’analyse utilise Ollama avec le modèle local `qwen2.5:7b-instruct` et lit les PDF avec `pdftotext` (paquet `poppler-utils`). Les titres et chemins analysés sont mémorisés dans `data/dossiers_analyses.json`.
