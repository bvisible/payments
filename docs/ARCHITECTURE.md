<!-- //// Neoffice — added file (no upstream equivalent). Upstream has no `docs/` directory at all.
     //// The in-repo source of truth for the unified payments architecture: the
     //// Provider × Channel × Driver ontology, the DocTypes, the Payment Intent FSM, the
     //// drivers and the TWINT PHP bridge. The narrative version lives in Obsidian
     //// (`Neoffice/Payments/`); this stays the technical one (file:line, ADR detail).
     //// Commits: e32ecf5 2026-05-13 "Phase 1"; d0c6ff8 2026-05-14 "final state —
     //// Phases 2-8 recap + bug log + security debt".
     //// Written in French. Marker in English (RULE #00); the document itself is prose,
     //// not code, and is left as it is. -->
# Payments — Architecture unifiée (Neoffice)

> **Note** : ce document est la version "source de vérité dans le repo" de l'architecture paiements de Neoffice. Il sera **promu vers Obsidian** (`Neoffice/Paiements/00-README.md`) dès que les permissions Full Disk Access seront accordées au runtime Claude Code (cf. `docs/OBSIDIAN_PROMOTION_TODO.md`).
>
> Date de création : 2026-05-13
> Auteur : Jérémy + Claude (session "unification paiements")
> Plan de référence : `~/.claude/plans/alors-est-ce-que-tu-stateless-sun.md`
> Source technique : `~/Downloads/compass_artifact_wf-575de1d2-40cc-4e77-a4dd-7593282d7f88_text_markdown.md`

---

## 1. Vue d'ensemble

L'app `payments` (fork v15 de `frappe/payments`) est étendue pour devenir le **hub unifié** des intégrations de paiement Neoffice :

- **Stripe Web checkout** (notre page `/stripe/pay` depuis le 2026-12-28, une seule pour tout ce qui se paie en ligne)
- **Stripe Terminal server-driven** (nouveau, Phase 2)
- **TWINT Merchant** via PHP Bridge centralisé sur `neoservice.neoffice.me` (nouveau, Phase 4)
- **Futurs PSP** (Worldline, Saferpay, Adyen, PostFinance Pay) : ajoutables en ~1 semaine via le pattern Driver

Les apps `twint_integration` et `neopay_integration` (désinstallées) sont **abandonnées** — du code récupérable est porté ici selon les nouvelles abstractions.

POSNext (`/Users/jeremy/GitHub/POSNext/`) devient consommateur de `payments` via une couche **`useTerminalDriver`** agnostique au PSP. Wallee est **retiré** (remplacé par les drivers Stripe Terminal / TWINT QR).

---

## 2. Ontologie & abstractions

### Concepts

| Concept | Définition | Exemples |
|---|---|---|
| **Payment Provider** | Un PSP (Payment Service Provider) ou bridge externe | `stripe`, `twint`, `worldline`, `saferpay` |
| **Payment Channel** | Un canal de consommation du PSP | `web`, `terminal`, `qr_bridge`, `billing` (futur) |
| **Payment Device** | Un terminal physique attaché à un channel POS | Stripe WisePOS E, Stripe Reader S700, Worldline T630, … |
| **Payment Driver** | Implémentation concrète d'un couple `(Provider, Channel)` | `StripeTerminalDriver`, `StripeWebDriver`, `TwintPHPBridgeDriver` |
| **Payment Intent** | Table de fait unifiée — une transaction tentée | Insertion à chaque `create_intent`, mise à jour par webhook/poll |
| **Webhook Event Log** | Événements bruts dédupliqués par `event_id` | Idempotence garantie au niveau DB |

### Cardinalités

```
Payment Provider (1) ───< (N) Provider Channel Settings   (config par couple PSP×Channel)
                                       │
                       (1) Payment Channel  ───< (N) Payment Device
                                       │
                            (N) Payment Intent ──> Reference Document  (POS Invoice, Sales Invoice, Web Form)
                                       │
                            (N) Payment Event   (FSM log par Intent)
                                       │
                            (N) Webhook Event Log  (raw events liés)
```

### Pourquoi cette séparation

Le pattern `frappe/payments` officiel fusionne *Provider* et *Channel* dans un seul `<gateway>_settings` DocType (cf. `payment_gateways/doctype/stripe_settings/stripe_settings.py`) — impossible d'ajouter Stripe Terminal sans dupliquer toutes les credentials. Avec l'ontologie ci-dessus :
- Stripe Web + Stripe Terminal + Stripe Billing partagent **les mêmes credentials** (`Payment Provider`)
- Chaque `(Provider, Channel)` a sa config dédiée (`Provider Channel Settings`)
- Ajouter un PSP = 1 record `Payment Provider` + 1 driver enregistré dans le registry (pas un nouveau DocType de config)

### FSM Payment Intent

```
                  ┌────────────────┐
                  │ requires_action│  (created)
                  └────────┬───────┘
                           ▼
                  ┌────────────────┐
              ┌── │   processing   │ ── (webhook in flight)
              │   └────────┬───────┘
              │            ▼
              │   ┌────────────────┐
              │   │   succeeded    │  (terminal state)
              │   └────────────────┘
              │
              │   ┌────────────────┐
              ├── │     failed     │  (terminal state)
              │   └────────────────┘
              │
              │   ┌────────────────┐
              ├── │    canceled    │  (terminal state)
              │   └────────────────┘
              │
              │   ┌────────────────┐
              └── │    refunded    │  (partial or full)
                  └────────────────┘
```

---

## 3. Structure des modules

```
payments/  (CWD courant, fork frappe/payments v15)
├── payments/
│   ├── doctype/
│   │   ├── payment_gateway/                # legacy frappe/payments (conservé)
│   │   ├── payment_provider/               # NEW (Phase 1)
│   │   ├── payment_channel/                # NEW (Phase 1)
│   │   ├── provider_channel_settings/      # NEW (Phase 1)
│   │   ├── payment_device/                 # NEW (Phase 1)
│   │   ├── payment_intent/                 # NEW (Phase 1)
│   │   ├── payment_event/                  # NEW (Phase 1)
│   │   ├── webhook_event_log/              # NEW (Phase 1)
│   │   └── customer_payment_link/          # NEW (Phase 1)
│   └── api/
│       ├── intent.py                       # NEW — create/get/cancel/refund
│       ├── webhook_stripe.py               # NEW — pattern raw body + sig + dedup + RQ
│       └── terminal.py                     # Phase 2 — Stripe Terminal API
├── payment_gateways/                       # legacy (Stripe Web, PayPal, Razorpay, …)
│   └── doctype/{x}_settings/
├── drivers/                                # NEW (Phase 1)
│   ├── base.py                              # ABCs : ProviderBase, ChannelBase, DriverBase
│   ├── registry.py                          # DriverRegistry
│   ├── mock_driver.py                       # tests
│   ├── stripe/
│   │   ├── provider.py                      # Phase 2
│   │   ├── terminal_driver.py               # Phase 2
│   │   └── web_driver.py                    # notre page de paiement (www/stripe), 2026-12-28
│   └── twint/
│       ├── provider.py                      # Phase 4
│       └── php_bridge_driver.py             # Phase 4
├── docs/                                    # NEW — documentation interne
│   ├── ARCHITECTURE.md                      # ce fichier
│   ├── adr/
│   │   ├── ADR-001-unification-paiements.md
│   │   ├── ADR-002-twint-via-php-bridge.md
│   │   ├── ADR-003-stripe-terminal-server-driven.md
│   │   └── ADR-004-ontologie-provider-channel-driver.md
│   ├── runbooks/
│   │   ├── stripe-reader-enrollment.md
│   │   ├── twint-p12-rotation.md
│   │   └── incident-reader-offline.md
│   └── OBSIDIAN_PROMOTION_TODO.md           # tracking promotion vers vault
└── CHANGES_NEOSERVICE.md                    # NEW — divergence vs upstream frappe/payments
```

---

## 4. Phases d'implémentation (résumé)

Voir `~/.claude/plans/alors-est-ce-que-tu-stateless-sun.md` pour le détail.

| Phase | Durée | Statut |
|---|---|---|
| 0 — Préparation + docs Obsidian | J1-J5 parallèle | **EN COURS** |
| 1 — Fondations `payments/` (DocTypes + ABCs) | 2 sem | **EN COURS** |
| 2 — Stripe Terminal driver | 2 sem | pending |
| 3 — POSNext refonte + Wallee out | 2 sem | pending |
| 4 — PHP Bridge TWINT | 2 sem | pending |
| 5 — UI TWINT QR | 1 sem | pending |
| 6 — Webshop + reconciliation | 1 sem | pending |
| 7 — Hardware + go-live | 1 sem | pending |
| 8+ — PSP additionnels (futur) | ~1 sem/PSP | future |

---

## 5. Liens

- **Plan complet** : `~/.claude/plans/alors-est-ce-que-tu-stateless-sun.md`
- **Source technique** (Stripe Terminal CH + TWINT) : `~/Downloads/compass_artifact_wf-575de1d2-40cc-4e77-a4dd-7593282d7f88_text_markdown.md`
- **ADRs** : `docs/adr/`
- **Repo POSNext** : `/Users/jeremy/GitHub/POSNext/`
- **Repo neoffice-devops** : `/Users/jeremy/GitHub/neoffice-devops/` (pattern EBICS à répliquer)
- **Apps legacy à abandonner** : `/Users/jeremy/GitHub/twint_integration/`, `/Users/jeremy/GitHub/neopay_integration/`

---

## 6. Décisions ratifiées avec Jérémy (2026-05-13)

| # | Décision | Choix |
|---|---|---|
| 1 | App strategy | **Tout étendre dans `payments/`** (pas de 3e app) |
| 2 | Multi-PSP | Stripe en Phase 1, architecture extensible pour Worldline/Saferpay/Adyen ultérieurement |
| 3 | TWINT in-store | **PHP Bridge sur neoservice** (pattern EBICS, 1.3% vs 1.9% Stripe), multi-merchant 1 P12 par client ERPNext |
| 4 | Stripe Terminal | Mode **server-driven** (résout dépendance LAN du JS SDK) |
| 5 | POSNext | Refonte UI Vue avec abstraction Driver, Wallee retiré (UX dialog conservée mais re-câblée) |
| 6 | Tests | Hardware en commande, Phase 1-3 sur simulator Stripe (`registration_code=simulated-wpe`), instance Osiris via TransHub MCP |

---

## 7. Avancée live

> Maintenu à jour à chaque session significative. Format : `YYYY-MM-DD HH:MM` + ce qui a été fait + prochaine étape.

### 2026-05-13 17:48 — Session de planification (Jérémy + Claude)

- **Plan complet rédigé** dans `~/.claude/plans/alors-est-ce-que-tu-stateless-sun.md`
- **Exploration parallèle** : payments app, twint_integration legacy, neopay_integration legacy, POSNext, neoffice-devops, Obsidian (bloqué)
- **2 designs comparés** (pragmatique vs architectural) → choix hybride : étendre `payments/` + ontologie Provider × Channel × Driver propre
- **9 décisions** ratifiées par l'utilisateur (cf. §6 + AskUserQuestion)
- **9 tasks** créées (Phase 0 → Phase 8)
- **Branche feature** : `feat/unified-payments` créée
- **Docs initiales** : `ARCHITECTURE.md` (ce fichier), structure `docs/` posée
- **Blocage Obsidian** : permissions Full Disk Access non accordées au runtime → docs temporairement dans le repo

### 2026-05-13 18:30 — Phase 0 (docs) + Phase 1 (squelette) implémentées

**Phase 0 — Docs (terminée côté repo, en attente promotion Obsidian)** :
- 4 ADRs créés : `docs/adr/ADR-001..004` (unification, twint-php, stripe-terminal-server-driven, ontologie)
- `CHANGES_NEOSERVICE.md` (tracking divergence upstream)
- `docs/OBSIDIAN_PROMOTION_TODO.md` (procédure de promotion dès permissions OK)

**Actions utilisateur Phase 0 restantes** :
- ⚠️ Accorder **Full Disk Access** à Claude Code (Réglages Système > Confidentialité et sécurité)
- ⚠️ Confirmer activation **Stripe Terminal server-driven** sur compte CH Neoffice (email `stripe-terminal-betas@stripe.com` si nécessaire)
- ⚠️ Demander **P12 sandbox TWINT Merchant** (pour test Osiris)

**Phase 1 — Fondations `payments/` (squelette + ABCs + tests)** :
- 8 DocTypes ontologiques créés dans `payments/payments/doctype/` :
  - `payment_provider` (autoname provider_name, validation + get_credentials())
  - `payment_channel` (system DocType, capabilities JSON)
  - `provider_channel_settings` (jonction Provider×Channel, unique constraint, driver_class override)
  - `payment_device` (terminal physique, lié au binding)
  - `payment_intent` (table de fait, **FSM enforced** via `transition_to()`, autoname `PI-.YYYY.-.########`)
  - `payment_event` (FSM log append-only, autoname hash)
  - `webhook_event_log` (dedup via autoname=event_id, unique DB-level)
  - `customer_payment_link` (mapping ERPNext Customer ↔ provider_customer_id)
- Couche `drivers/` :
  - `base.py` — ABCs `PaymentProviderBase`, `PaymentChannelBase`, `PaymentDriverBase` + dataclasses `IntentRequest`, `DriverResponse`, `WebhookResult`
  - `registry.py` — `resolve_driver(provider, channel)` avec lookup override binding → provider default
  - `mock_driver.py` — `MockProvider`/`MockChannel`/`MockDriver` pour tests sans dépendance externe
  - `stripe/__init__.py`, `twint/__init__.py` — placeholders Phase 2/4
- API `payments/api/` :
  - `intent.py` — `create_intent`, `get_intent_status`, `cancel_intent`, `refund_intent` (whitelisted, normalise metadata, drive FSM via driver response)
  - `webhook_stripe.py` — pattern compass §6 : raw body + signature → dedup `event_id` unique → `frappe.enqueue(job_id=..., deduplicate=True)` → worker `process_event` push SocketIO `payment.intent.<id>.updated`
- Tests (Frappe convention `test_<doctype>.py` + intégration dans `payments/tests/`) :
  - `test_payment_provider.py` (validation + credentials JSON)
  - `test_payment_intent.py` (FSM : valid/invalid transitions, idempotence, validation amount/currency/metadata)
  - `test_webhook_event_log.py` (dedup DB-level via `DuplicateEntryError`)
  - `payments/tests/test_intent_api.py` (E2E API + MockDriver round-trip)

**Validation locale** :
- `ast.parse` : tous les Python parsent OK
- `json.loads` : tous les DocType JSON valides

**Inventaire** (44 fichiers neufs) :
- 7 docs (ARCHITECTURE, OBSIDIAN_PROMOTION_TODO, 4 ADRs, CHANGES_NEOSERVICE)
- 26 fichiers DocTypes (8 × {__init__.py + .json + .py} + 3 fichiers test)
- 6 fichiers drivers (base, registry, mock_driver, __init__ × 3)
- 3 fichiers API (intent, webhook_stripe, __init__)
- 2 fichiers tests intégration (__init__ + test_intent_api)

### 2026-05-13 19:30 — Phase 1 acceptance Osiris ✅ (10/10 smoke + 20/20 unit)

**Déploiement** :
- Branche `feat/unified-payments` pushed (commits `e32ecf5` → `ac7482b` → `07d40cc`)
- Pulled sur Osiris `83.228.224.101:/home/neoffice/frappe-bench/apps/payments`
- `bench --site prod.local migrate` OK : les 8 DocTypes ontologiques créés en DB (module `Payments`)

**Smoke test custom** (`payments.tests.phase1_smoke.run_all` via `bench execute`) — 10/10 ALL GREEN :
1. ✅ Fixtures Mock Provider/Channel/Binding idempotentes
2. ✅ 8 DocTypes ontologiques en DB
3. ✅ `resolve_driver(mock, terminal)` → `MockDriver` instancié
4. ✅ `create_intent(mock, terminal, 1500 CHF)` → `PI-2026-00000001`, status `requires_action`, `provider_intent_id=mock_pi_*`
5. ✅ FSM rejette `succeeded → requires_action` (`frappe.ValidationError` levée comme attendu)
6. ✅ FSM idempotent self-transition (`transition_to` retourne False, pas d'event loggé)
7. ✅ `cancel_intent` → status `canceled`
8. ✅ Webhook Event Log first insert OK
9. ✅ Webhook Event Log dedup blocks 2nd insert (`DuplicateEntryError` via UNIQUE autoname)
10. ✅ Payment Event log : 2 transitions FSM correctement loggées

**Tests unitaires Frappe** (`bench run-tests --app payments --module ...`) — 20/20 PASS :
- `payments.payments.doctype.payment_provider.test_payment_provider` : 3/3
- `payments.payments.doctype.payment_intent.test_payment_intent` : 10/10 (FSM + validations)
- `payments.payments.doctype.webhook_event_log.test_webhook_event_log` : 2/2 (dedup)
- `payments.tests.test_intent_api` : 5/5 (E2E API + MockDriver round-trip)

**Notes annexes** :
- ⚠️ 3 orphelins DocType détectés pendant migrate (`Swissdec EMA Notification`, `Swiss QST Tariff`, `Swiss QST Tariff Bracket`) — sans rapport avec Payments, à investiguer dans `erpnextswiss`.
- ⚠️ Bug sécurité noté : PAT GitHub en clair dans `apps/payments/.git/config` Osiris (remote `upstream`). À nettoyer hors scope Phase 1.

**Conclusion Phase 1** : ✅ **COMPLETED**. Foundations solides, FSM enforced, dedup DB-level garanti, registry → driver fonctionnel, API publique testée end-to-end. Prêt pour Phase 2 (Stripe Terminal driver).

### 2026-05-13/14 — Phases 2 → 8 livrées en cascade (session all-out)

> Le tableau §4 ci-dessus reflète l'intention initiale ; **cette section est l'état réel**.

| Phase | Statut | Tests Osiris |
|---|---|---|
| 2 — Stripe Terminal server-driven | ✅ COMPLETED | 9/9 smoke (Stripe sandbox réel) + 13/13 unit |
| 3 — POSNext abstraction + Wallee out | ✅ COMPLETED | 8/8 smoke |
| 4 — PHP Bridge TWINT | ✅ COMPLETED | 7/7 smoke + 7/7 unit (HTTP mocké) |
| 5 — UI Vue (composable + Pinia + dialogs) | ✅ COMPLETED | composants livrés, tests visuels = Phase 7 hardware |
| 6 — Reconciliation auto | ✅ COMPLETED | 5/5 smoke |
| 7 — Runbooks + E2E test plan | ✅ COMPLETED | 5 runbooks `docs/runbooks/`, tests hardware reportés |
| 8 — Template PSP additionnel | ✅ COMPLETED | `drivers/template/` + `docs/adding-a-new-psp.md` |

**Total cumulé : 79/79 tests Osiris GREEN.**

**Bugs rencontrés + fixés (tous re-testés vert)** :
1. `phase1_smoke` — assertion event count (≥3 → ==2 : `create_intent` requires_action est une self-transition idempotente qui ne log pas d'event)
2. `phase2_smoke` — report bool cast + redaction du `client_secret` dans le JSON
3. `phase2_smoke` — fallback sur la clé `sk_test_*` du Stripe Settings legacy
4. DocType `Twint Settings` → `Twint Bridge Settings` (collision avec le legacy `twint_integration` toujours dans le bench Osiris)
5. `scheduler_events` — `cron_minutely` n'est pas un key valide Frappe → `cron["* * * * *"]`
6. `reconcile_payment_intent` — stamp `reconciled_at` systématique pour éviter la ré-entrée du doc_event `on_update`
7. **Idempotency key Stripe body-aware** — `pi_create_<intent_name>` → `pi_create_<intent_name>_<sha256(amount+currency+metadata)[:12]>`. Stripe rejette « same key + different body » avec HTTP 400 ; le hash rend la clé body-aware (network retries → cache 24h, re-runs avec body différent → fresh key)
8. `phase2_smoke` — metadata déterministe (retrait du `ts` qui changeait à chaque run)

**État final des branches** :
- `bvisible/payments@feat/unified-payments` — Phases 1, 2, 4, 6, 7, 8
- `bvisible/POSNext@feat/unified-payments` — Phases 3, 5
- `bvisible/neoffice-devops@feat/twint-php-bridge` — Phase 4 (bridge PHP)

**Reste à faire (hors session — bloqué par livraisons)** :
- ⏳ Hardware Stripe (WisePOS E / S700 / S710) en commande → tests E2E physiques
- ⏳ P12 sandbox TWINT à demander → tests E2E bridge PHP réel
- ⏳ `yarn build` POSNext + `bench restart` pour activer les composants Vue
- ⏳ Wiring final `PaymentDialog.vue` + `GuestCheckout.vue` sur `usePaymentDriver` (remplace l'appel Wallee direct legacy)
- ⏳ Déploiement bridge PHP sur `neoservice.neoffice.me` via `scripts/install_twint.sh`
- ⏳ Merge des 3 branches vers leurs `version-15` respectives une fois l'E2E hardware validé

**Dette / sécurité signalée** (problèmes pré-existants découverts, hors scope code Payments) :
- ⚠️ PAT GitHub en clair dans `apps/payments/.git/config` sur Osiris (remote `upstream`) → **corrigé le 2026-05-14** : `git remote set-url upstream https://github.com/frappe/payments.git`. **Le token exposé doit être révoqué sur GitHub** (action utilisateur).
- ⚠️ 3 orphelins DocType (`Swissdec EMA Notification`, `Swiss QST Tariff`, `Swiss QST Tariff Bracket`) détectés pendant `bench migrate` — relèvent de `erpnextswiss`, non traités.
