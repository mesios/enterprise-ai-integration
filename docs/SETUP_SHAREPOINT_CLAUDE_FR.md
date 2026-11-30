# Brancher un vrai SharePoint et Claude

Ce guide passe le projet du mode démo (fichiers synthétiques, résumé déterministe) à une vraie
intégration : lecture d'une bibliothèque SharePoint via Microsoft Graph, et résumé exécutif rédigé
par Claude. Compter environ 1 h la première fois.

> **Règle d'or.** Utiliser uniquement **ton propre tenant Microsoft 365** et des **documents
> synthétiques** (ceux du dossier `data/legacy_sources/` suffisent). Jamais le tenant ni les
> données d'un employeur ou d'un client.

---

## 1. Un tenant Microsoft 365 à toi

1. Souscrire **Microsoft 365 Business Basic** (environ 6 € HT par utilisateur et par mois en
   engagement annuel ; un essai gratuit d'un mois est parfois proposé). Un seul utilisateur suffit.
2. Tu obtiens un domaine du type `tonnom.onmicrosoft.com` et un compte administrateur global.

## 2. Le site SharePoint de démo

1. Ouvrir SharePoint (`https://tonnom.sharepoint.com`) → **Créer un site** → **Site d'équipe**,
   nom : `PT-Engineering`.
2. Dans la bibliothèque **Documents**, créer trois dossiers :
   `Tendering`, `Suppliers`, `RD-Confidential`.
3. Y déposer les fichiers synthétiques :
   - `data/legacy_sources/sharepoint_tendering/*` → `Tendering`
   - `data/legacy_sources/box_suppliers/*` → `Suppliers`
   - `data/legacy_sources/sharepoint_rd_confidential/*` → `RD-Confidential`

   SharePoint refuse les noms commençant par `~$` (fichier de verrou) et parfois les fichiers
   vides : ignorer ces deux-là.
4. Optionnel, pour la démo : ajouter un dossier `Divers` (non mappé : il restera visible par
   l'admin seulement), un fichier Word `.docx`, et partager un fichier avec un lien « Tout le
   monde » pour voir l'alerte *anonymous link*.

Correspondance dossier → droits (modifiable avec `SHAREPOINT_FOLDER_MAP`) :

| Dossier SharePoint | Source Doc Hub | Rôles autorisés |
|---|---|---|
| `Tendering` | `sharepoint_tendering` | tendering_engineer, engineering_lead, admin |
| `Suppliers` | `sharepoint_suppliers` | tendering_engineer, procurement, engineering_lead, admin |
| `RD-Confidential` | `sharepoint_rd_confidential` | rd_lead, admin |
| tout autre dossier | `sharepoint_unmapped` | admin (refus par défaut) |

## 3. L'application dans Microsoft Entra ID

1. `https://entra.microsoft.com` → **Applications** → **Inscriptions d'applications** →
   **Nouvelle inscription**. Nom : `PT AI Harness`, comptes de **cet annuaire uniquement**,
   pas d'URI de redirection.
2. Noter l'**ID d'application (client)** et l'**ID de l'annuaire (locataire)**.
3. **Certificats et secrets** → **Nouveau secret client** (expiration courte, 6 mois par
   exemple). Copier la **valeur** tout de suite : elle n'est affichée qu'une fois.
4. **Autorisations d'API** → **Ajouter** → **Microsoft Graph** → **Autorisations
   d'application** → cocher **`Sites.Selected`** → **Accorder le consentement d'administrateur**.

`Sites.Selected` ne donne accès à **aucun** site tant qu'on ne l'accorde pas explicitement
(étape 4). C'est le principe du moindre privilège.

> Variante plus simple mais moins propre : `Sites.Read.All` (lecture de tous les sites du
> tenant). Acceptable sur un tenant de démo vide ; dans ce cas, sauter l'étape 4.

## 4. Autoriser l'application sur ce seul site

Avec **Graph Explorer** (`https://developer.microsoft.com/graph/graph-explorer`), connecté avec
ton compte administrateur :

1. Consentir à la permission déléguée `Sites.FullControl.All` (onglet *Modify permissions*) :
   elle est nécessaire pour accorder des droits sur un site.
2. Récupérer l'identifiant du site :
   ```
   GET https://graph.microsoft.com/v1.0/sites/tonnom.sharepoint.com:/sites/PT-Engineering
   ```
   Copier la valeur `id` (de la forme `tonnom.sharepoint.com,<guid>,<guid>`).
3. Accorder la lecture à l'application :
   ```
   POST https://graph.microsoft.com/v1.0/sites/{id}/permissions
   Content-Type: application/json

   {
     "roles": ["read"],
     "grantedToIdentities": [{
       "application": { "id": "<ID d'application (client)>", "displayName": "PT AI Harness" }
     }]
   }
   ```
   Réponse attendue : `201 Created`.

## 5. La clé Claude

1. `https://platform.claude.com` → créer un compte → **Billing** : acheter quelques crédits
   (5 à 10 $ suffisent largement) et fixer une **limite de dépense**.
2. **Settings → API keys** → **Create key** (expiration courte). La clé commence par `sk-ant-`
   et n'est affichée qu'une fois.
3. Modèle par défaut : `claude-sonnet-5-5` (2 $ / 10 $ par million de tokens en entrée / sortie).
   Un résumé ≈ 4 000 tokens en entrée et 300 en sortie, soit environ **1 centime** par analyse.

## 6. Configurer et tester

```bash
cp .env.example .env        # puis remplir .env (il est ignoré par git)
pip install -r requirements.txt

python -m src.connectors.sharepoint_graph check   # jeton, site, bibliothèque, mapping des dossiers
python -m src.connectors.sharepoint_graph sync    # export + migration dans le Doc Hub
streamlit run app.py
```

Dans l'application :
- barre latérale → **Claude (Anthropic API)** pour le résumé exécutif ;
- **⟳ Sync from SharePoint** : l'onglet *Data migration* affiche alors le site réel, les
  fichiers téléchargés ou inchangés, les liens « open ↗ » vers SharePoint et les alertes de
  partage anonyme ;
- **Reset to synthetic demo data** pour revenir au mode hors ligne.

Ce qui reste synthétique : la PLM (BOM, pièces, ECO) et la base de connaissances (second brain).

### Erreurs fréquentes

| Message | Cause probable |
|---|---|
| `token request failed (invalid_client)` | secret erroné ou expiré, ou mauvais `M365_CLIENT_ID` |
| `Graph call failed (accessDenied) — the app has no access to this site` | étape 4 non faite, ou consentement admin manquant à l'étape 3 |
| `check SHAREPOINT_SITE` | URL du site mal saisie (ex. `https://tonnom.sharepoint.com/sites/PT-Engineering`) |
| `Library '…' not found` | `SHAREPOINT_LIBRARY` ne correspond à aucune bibliothèque ; laisser vide pour « Documents » |
| Résumé marqué `offline_fallback (API error: …)` | clé Claude invalide, crédits épuisés ou nom de modèle erroné |
| Résumé marqué `offline_fallback (daily LLM quota reached)` | quota `LLM_MAX_CALLS_PER_DAY` atteint |

## 7. Mettre la démo en ligne (VPS Hostinger, OVH…)

- `APP_PASSWORD` obligatoire, et `LLM_MAX_CALLS_PER_DAY` bas (20 à 50).
- `.env` en `chmod 600`, jamais dans git ni dans une archive partagée.
- HTTPS devant Streamlit (Caddy ou Nginx), Streamlit écoutant seulement sur `127.0.0.1`.
- Secret Entra à expiration courte ; le révoquer dès qu'il n'est plus utilisé.
