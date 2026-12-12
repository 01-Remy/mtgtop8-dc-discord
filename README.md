# MTGTop8 → Discord : top 8 Duel Commander

Poste chaque jour sur Discord le top 8 des nouveaux tournois Duel Commander (≥ 2 étoiles) publiés sur MTGTop8 : un message par tournoi, avec pseudo, commandant et lien vers la decklist.

## Installation

1. **Webhook Discord** : Paramètres du salon → Intégrations → Webhooks → Nouveau webhook → Copier l'URL.
2. **Dépôt GitHub** : crée un dépôt public et pousse-y ces fichiers (dont `.github/workflows/daily.yml`).
3. **Secret** : Settings → Secrets and variables → Actions → New repository secret
   - Name : `DISCORD_WEBHOOK_URL`
   - Value : l'URL du webhook
4. **Test** : Actions → « Top 8 Duel Commander -> Discord » → Run workflow, en cochant `dry_run`. Les messages s'affichent dans les logs sans être postés.
5. **Premier vrai lancement** : relance sans `dry_run`. Les tournois des 7 derniers jours sont postés, puis seuls les nouveaux le seront chaque jour vers 18h.

## Réglages (variables d'environnement)

| Variable | Défaut | Rôle |
|---|---|---|
| `MIN_STARS` | 2 | Étoiles minimum |
| `BACKFILL_DAYS` | 7 | Historique posté au premier lancement |
| `MAX_PAGES` | 3 | Pages « Last events » parcourues |
| `DRY_RUN` | 0 | `1` = affiche sans poster |

## Fonctionnement

- `state.json` mémorise les ID de tournois déjà traités ; le workflow le recommit après chaque exécution. Supprime-le pour refaire un premier lancement.
- Un tournoi trouvé sans decklist publiée est retenté le lendemain.
- Les tournois postés en retard sur MTGTop8 sont bien rattrapés, car la détection se fait par ID et non par date.

## Test en local

```bash
pip install -r requirements.txt
DRY_RUN=1 python scraper.py
```
