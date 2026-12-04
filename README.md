# Flight Deal Watcher

Skript, ktorý 2x denne skenuje najlacnejšie letenky z vybraných letísk (BTS, VIE, BUD, PRG)
kamkoľvek, porovnáva ceny s vlastným historickým mediánom danej trasy a posiela email, keď
cena výrazne klesne pod normál (možná chybová cena / genuinný deal). Dopĺňa to o priame
ceny Ryanairu z BTS a VIE a o RSS feedy z deal-stránok.

## Ako to funguje

```
GitHub Actions (cron 06:00 a 16:00 UTC, alebo ručne)
  │
  ├─ Travelpayouts Data API  →  BTS, VIE, BUD, PRG: one_way + return, "kamkoľvek"
  ├─ Ryanair fare finder     →  len BTS a VIE: najlacnejší one-way let do každej destinácie
  │       │
  │       ├─ ulož do price_history (Supabase), jedným dávkovým insertom
  │       └─ porovnaj s mediánom danej trasy (z doterajšej histórie)
  │             → ak cena <= 55 % mediánu A úspora >= 30 EUR → deal
  │
  ├─ RSS feed (The Flight Deal) → filter podľa miest/krajín → rss_seen
  │
  └─ Ak sa niečo našlo → email cez Gmail SMTP (s priamym linkom na let)
     Deal sa označí ako odoslaný (alerts_sent) až PO úspešnom odoslaní mailu.
```

Každý zdroj má vlastný `trip_type` (`one_way`, `return`, `one_way_ryanair`), takže medián sa
nikdy nemieša medzi zdrojmi. Ryanair ceny sú skutočné ceny dopravcu, Travelpayouts sú cache
z vyhľadávaní.

## Súbory

| Súbor | Účel |
|---|---|
| `flight_deal_watcher.py` | Hlavný skript |
| `requirements.txt` | Python závislosti |
| `.github/workflows/flight_deal_watcher.yml` | GitHub Actions (cron + ručné spustenie s voliteľným testovacím mailom) |

## Sledované letiská

- Travelpayouts: `BTS`, `VIE`, `BUD`, `PRG` (`ORIGINS` v skripte)
- Ryanair: `BTS`, `VIE` (`RYANAIR_ORIGINS`), okno `RYANAIR_DAYS_AHEAD` = 120 dní

## Setup

### 1. Supabase (databáza)
1. Vytvor projekt na [supabase.com](https://supabase.com) (free tier, EU región)
2. **Settings → Database → Connection string → URI** (variant "Session pooler")
3. Username musí byť v tvare `postgres.PROJECT_REF` (nie len `postgres`)
4. Tabuľky `price_history`, `alerts_sent`, `rss_seen` a index si skript vytvorí sám pri
   každom pripojení. Ak ich v nejakom projekte nevidíš, pozeráš do iného projektu, než na
   ktorý ukazuje `DATABASE_URL`.

### 2. Gmail App Password (odosielanie mailu)
Podrobne a s riešením problémov: [Gmail: nastavenie a kontrola účtu](#gmail-nastavenie-a-kontrola-účtu).

### 3. Travelpayouts token
1. Zaregistruj sa na [travelpayouts.com](https://www.travelpayouts.com)
2. **Profile → API token** (nie marker/partner ID, je to iná hodnota)
3. Over ho v prehliadači:
   `https://api.travelpayouts.com/v1/prices/cheap?origin=VIE&destination=-&currency=eur&token=TVOJ_TOKEN`

### 4. GitHub Secrets
Repo → **Settings → Secrets and variables → Actions → New repository secret**

| Secret | Povinný | Poznámka |
|---|---|---|
| `TRAVELPAYOUTS_TOKEN` | áno | z kroku 3 |
| `GMAIL_ADDRESS` | áno | celá adresa odosielajúceho účtu (`meno@gmail.com`) |
| `GMAIL_APP_PASSWORD` | áno | 16-znakové app password, nie bežné heslo |
| `ALERT_TO` | nie | kam chodí mail (default = `GMAIL_ADDRESS`) |
| `DATABASE_URL` | áno | z kroku 1 |
| `AVIASALES_MARKER` | nie | Travelpayouts partner ID pre affiliate odkazy |

Skript z `GMAIL_APP_PASSWORD` odstráni medzery, nezlomiteľné medzery aj nový riadok, takže
heslo v tvare `abcd efgh ijkl mnop` je v poriadku.

### 5. Prvý test
Actions → Flight Deal Watcher → **Run workflow** → zaškrtni **Send a test e-mail**.
Do pár minút musí prísť skúšobný mail. Skontroluj aj Supabase (`price_history` by mal rásť).

## Gmail: nastavenie a kontrola účtu

Skript posiela mail cez `smtp.gmail.com` s **App Password**. Bežné heslo k účtu nefunguje.

### Čo musí platiť
1. **2-krokové overenie je zapnuté**: [myaccount.google.com/security](https://myaccount.google.com/security)
   → *2-Step Verification*. Bez neho Google App Passwords vôbec neponúka.
2. **App Password existuje a je aktuálne**: [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords).
   **Zmena hesla k Google účtu zruší všetky app passwords.** Po každej zmene hesla treba
   vytvoriť nové a vložiť ho do secretu `GMAIL_APP_PASSWORD`.
3. **`GMAIL_ADDRESS` je rovnaký účet**, v ktorom bolo app password vytvorené (celá adresa).
4. Ak stránka App Passwords chýba, dôvod býva jeden z týchto: 2-krokové overenie nie je
   zapnuté, účet používa len bezpečnostné kľúče, je v *Advanced Protection Program*, alebo ide
   o firemný/školský účet, kde to vypol administrátor.

### Čo skontrolovať v Google účte pri chybe
- [myaccount.google.com/notifications](https://myaccount.google.com/notifications) a *Security →
  Recent security activity*: hľadaj upozornenie na zablokované alebo podozrivé prihlásenie.
  Ak tam je, potvrď *Yes, it was me*.
- Inbox: mail od Google *Critical security alert* po zmene hesla alebo po neúspešných
  prihláseniach.
- Pár hodín počkať. Po opakovaných neúspešných prihláseniach vie Google dočasne blokovať
  ďalšie pokusy.
- Voliteľne: [accounts.google.com/DisplayUnlockCaptcha](https://accounts.google.com/DisplayUnlockCaptcha)
  (starší spôsob povolenia nového zariadenia, na niektorých účtoch už nemusí mať účinok).

### Lokálny test (rozlíši chybu účtu od blokovania GitHub runnerov)
Spusti u seba, heslo sa zadáva skryto a nikam sa neukladá:

```python
import smtplib, getpass
addr = input("Gmail: ").strip()
pw = "".join(getpass.getpass("App password: ").split())
with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
    s.starttls()
    s.login(addr, pw)
    print("LOGIN OK")
```

| Výsledok lokálne | Čo to znamená |
|---|---|
| `LOGIN OK` | Účet a heslo sú v poriadku. Ak v Actions stále padá, problém je v secrete (preklep, zlý `GMAIL_ADDRESS`) alebo Google blokuje IP adresy GitHub runnerov |
| `SMTPAuthenticationError 535` | Heslo je zlé alebo zrušené, vytvor nové |
| `SMTPServerDisconnected` aj lokálne | Blokovanie na úrovni účtu, pozri kontrolu vyššie |

### Čo skript robí pri zlyhaní mailu
- Skúsi port 587 (STARTTLS) aj 465 (SSL), obe 2x s pauzou 15 s.
- Deal sa **neoznačí** ako odoslaný, takže príde pri ďalšom behu.
- Beh skončí červený a vypíše, ktorý krok zlyhal a čo skontrolovať.

Ak Google blokuje len GitHub runnery, alternatívou je iný SMTP poskytovateľ (napr. Brevo,
Resend) alebo oznámenie cez GitHub issue. V skripte to zatiaľ nie je.

## Čítanie logu

Každý beh vypíše časy krokov:

```
[TIME] BTS (one_way): 191 fares, fetch 0.3s, store 4.1s
[TIME] BTS (one_way_ryanair): 31 fares, ...
[TIME] run finished after 41.2s
```

| Riadok v logu | Význam |
|---|---|
| `[WARN] ... empty 'data' for origin=XXX trip_type=return` | Travelpayouts nemá pre túto trasu spiatočné ceny, beh nezhodí |
| `[WARN] RSS feed looks broken or unreachable` | Feed je nedostupný alebo zmenený, beh nezhodí |
| `[INFO] carriers in Travelpayouts data for BTS one_way: FR=.., W6=..` | Ktorí dopravcovia sú v dátach Travelpayouts. `W6` je Wizz Air |
| `Nothing above threshold this run.` | Žiadny deal, mail sa neposielal |
| `Sent alert with N price deal(s)...` | Mail odišiel |
| `[ERROR] ... Gmail ...` | Pozri sekciu Gmail vyššie |
| `N problem(s) in this run` | Zoznam chýb na konci, beh skončí červený |

## Dohnanie zmeškaných alertov

Ak mail dlhšie nechodil, staršie deals sú v `alerts_sent` označené ako odoslané. Aby prišli
znova, spusti v SQL Editore **toho Supabase projektu, na ktorý ukazuje `DATABASE_URL`**:

```sql
DELETE FROM alerts_sent WHERE sent_at >= '2026-11-27';
DELETE FROM rss_seen   WHERE seen_at  >= '2026-11-27';
```

Dátum uprav podľa toho, odkedy mail nechodil. RSS môže poslať aj staršie príspevky naraz.

## Kedy príde prvý email

- **RSS vrstva**: môže prísť hneď, ak niektorý feed spomenie sledované mesto.
- **Cenová anomália**: potrebuje min. 5 predchádzajúcich pozorovaní na danú trasu
  (`MIN_SAMPLES_FOR_BASELINE`). Pri behu 2x denne je to zhruba 3 dni. Ryanair (nový
  `trip_type`) začína s prázdnou históriou, takže jeho alerty začnú až po týchto dňoch.

## Nastaviteľné prahy (v skripte)

| Konštanta | Default | Význam |
|---|---|---|
| `MIN_SAMPLES_FOR_BASELINE` | 5 | koľko pozorovaní na trasu pred prvým vyhodnotením |
| `DEAL_RATIO_THRESHOLD` | 0.55 | alert ak cena <= 55 % mediánu |
| `MIN_ABSOLUTE_SAVING_EUR` | 30 | ignoruj anomálie s úsporou pod 30 EUR |
| `RYANAIR_DAYS_AHEAD` | 120 | okno odletov pre Ryanair |

## Ryanair: čo to je a aké sú riziká

Skript číta fare finder `services-api.ryanair.com/farfnd/v4/oneWayFares`, ktorý stojí za
stránkou Ryanairu s lacnými letenkami. Vracia najlacnejší one-way let do každej destinácie.

- **Nie je to oficiálne API.** Môže sa zmeniť bez upozornenia. Skript vtedy skončí červený
  (zmenený formát vyvolá `ValueError`), ostatné zdroje bežia ďalej.
- **Obchodné podmienky Ryanairu** automatizované sťahovanie zakazujú. Používame minimum:
  2 požiadavky na beh (BTS, VIE), 2x denne, s identifikovateľným `User-Agent`.
- Odkaz v maile vedie na vyhľadávanie Ryanairu pre daný deň. Skutočnú dostupnosť a cenu
  treba potvrdiť na stránke.
- Rozhranie vracia jednu stránku (zhruba 30 až 55 destinácií z BTS a VIE). Ak by pribudla
  ďalšia, skript to zapíše do logu.

## Ďalšie zdroje, ktoré sme skontrolovali

| Zdroj | Výsledok | Stav |
|---|---|---|
| **Ryanair** | Verejný fare finder funguje bez prihlásenia | **Zapojené** (BTS, VIE) |
| **Wizz Air** | Nemá oficiálne API. Stránka je za AWS WAF s overením človeka a ceny sa dajú získať len scrapermi, ktoré ochranu obchádzajú (napr. platné aktory na Apify). Obchádzanie ochrany nerobíme | Nezapojené. Do logu sa vypisuje, koľko záznamov z Travelpayouts patrí Wizzu (`W6 = N`), podľa toho sa rozhodne, či je v jeho dátach |
| **Wizz Discount Club** | Zľavy sa dajú sledovať ručne, bez automatizácie | Ručne |
| **Kiwi.com** | Web má CAPTCHA. Oficiálne rozhranie (Tequila) vyžaduje registráciu a API kľúč, otvorenosť novej registrácie sme nepotvrdili | Nezapojené, možné po získaní kľúča |
| **Pelikan.sk** | Cestovná kancelária bez verejného API, web za Cloudflare. Nenašli sme spôsob, ako ceny čítať bez scrapingu stránky | Nezapojené |

## Známe obmedzenia

- **Secret Flying** bol z `RSS_FEEDS` odstránený (4. 12. 2026): jeho `/feed/` vracia
  HTML stránku, nie RSS. Ak nájdeš funkčnú RSS adresu, pridaj ju späť do `RSS_FEEDS`.
- **RSS keyword matching** je jednoduchý substring (nie NLP), zachytí "Vienna", nezachytí
  len "VIE".
- **Aviasales odkazy** v maile nie sú affiliate-tracked, kým nenastavíš `AVIASALES_MARKER`.
- Rovnaká cena na rovnakej trase z dvoch zdrojov sa v `alerts_sent` počíta ako jeden deal.
- Toto **nenahrádza** platené služby ako Going.com premium, ide len o štatistickú anomáliu.

## Prečo nie automatizovaný scraping FB skupín

Facebook zakazuje automatizovaný zber dát vo svojich podmienkach používania, aj len na
čítanie. Riziko je zablokovanie osobného účtu. Namiesto toho projekt používa verejné
rozhrania a RSS feedy.
