# Jira MCP Batch

Application Python qui lit les tickets Jira et met à jour automatiquement une codebase en utilisant le GitHub Copilot SDK et le MCP server Jira.

## Prérequis

- Python 3.11+
- [GitHub Copilot CLI](https://docs.github.com/en/copilot/github-copilot-in-the-cli) installé et dans le PATH (avec licence Copilot active)
- [uv](https://docs.astral.sh/uv/getting-started/installation/) installé (pour `uvx mcp-atlassian`)
- Un token API Jira : https://id.atlassian.com/manage-profile/security/api-tokens

## Installation

```bash
pip install -e .
```

## Configuration

Créer un fichier `.env` à la racine du projet :

```env
JIRA_URL=https://votre-instance.atlassian.net
JIRA_USERNAME=votre.email@exemple.com
JIRA_API_TOKEN=votre_token_api
CODEBASE_PATH=default_app
```

## Utilisation

### Via le script (recommandé)

Le script charge automatiquement le `.env` :

```bash
# Linux / macOS
./run.sh

# Windows
run.cmd
```

### Directement avec la CLI

```bash
jiramcpbatch \
  --jira-url https://votre-instance.atlassian.net \
  --jira-username votre.email@exemple.com \
  --jira-token VOTRE_TOKEN \
  --codebase-path ./mon-projet
```

### Mode dry-run (simulation)

Décrit les changements sans modifier de fichiers :

```bash
./run.sh --dry-run
```

### Options

| Option | Env var | Description |
|---|---|---|
| `--codebase-path` | `CODEBASE_PATH` | Chemin de la codebase à modifier (défaut: `default_app`) |
| `--jira-url` | `JIRA_URL` | URL de l'instance Jira |
| `--jira-username` | `JIRA_USERNAME` | Email / username Jira |
| `--jira-token` | `JIRA_API_TOKEN` | Token API Jira |
| `--jql` | — | Requête JQL (défaut: `status = 'To Do' ORDER BY created DESC`) |
| `--max-tickets` | — | Nombre max de tickets à traiter (défaut: 5) |
| `--model` | — | Modèle LLM (défaut: `claude-sonnet-4-6`) |
| `--dry-run` | — | Simulation sans modification de fichiers |

## Fonctionnement

1. **Découverte** : recherche les tickets Jira via JQL en utilisant le MCP `mcp-atlassian`
2. **Traitement** : pour chaque ticket, lit le titre (objectif) et la description (instructions), puis implémente les changements dans la codebase
