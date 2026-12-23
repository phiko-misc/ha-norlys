# Vejledning: Norlys Charging i Home Assistant

[English version](guide.md)

Denne vejledning viser, hvordan du henter nøglerne hos Monta, sætter integrationen op og bruger
den i hverdagen. README'en er den fulde reference; her er den korte vej med billeder.

*Integrationen og dens formularer er på engelsk, så knapper og felter står på engelsk herunder.
Skærmbillederne er fra en testinstallation med opdigtede ladedata, ikke fra en rigtig konto.
Dine tal vil være anderledes.*

## Indhold

1. [Før du starter](#1-før-du-starter)
2. [Hent Client ID og Client secret hos Monta](#2-hent-client-id-og-client-secret-hos-monta)
3. [Installér integrationen med HACS](#3-installér-integrationen-med-hacs)
4. [Tilføj integrationen](#4-tilføj-integrationen)
5. [Daglig brug](#5-daglig-brug)
6. [Ændr indstillinger](#6-ændr-indstillinger)
   - [Energitillæg for en måned](#61-energitillæg-for-en-måned-energy-surcharge-for-a-month)
   - [Gebyrer og faktura for en måned](#62-gebyrer-og-faktura-for-en-måned-fees-and-invoice-for-a-month)
   - [Synkronisering](#63-synkronisering-synchronisation)
   - [Abonnementsvilkår fra en måned](#64-abonnementsvilkår-fra-en-måned-subscription-terms-from-a-month)
7. [Hvis noget går galt](#7-hvis-noget-går-galt)

## 1. Før du starter

Du skal bruge:

- Home Assistant 2026.3.0 eller nyere med [HACS](https://hacs.xyz) installeret.
- Den Monta-konto, du lader med (den i Monta-appen).
- Vilkårene for dit ladeabonnement hos Norlys: inkluderede kWh pr. måned og månedsprisen. Du
  finder dem i Mit Norlys under **Abonnementer → Opladning**.

## 2. Hent Client ID og Client secret hos Monta

Integrationen læser dine opladninger gennem Montas dokumenterede **Public API**. Til det
opretter du en *API-applikation* hos Monta, som giver dig et **Client ID** og en **Client
secret**.

Følg Montas egen vejledning: **[docs.public-api.monta.com](https://docs.public-api.monta.com)**.
Monta holder den opdateret, hvis deres sider ændrer sig. Kort fortalt står der i den:

- API-applikationer oprettes i **Monta Hub** under **Profile → Applications**
  ([hub.monta.app/profile/applications](https://hub.monta.app/profile/applications)).
- Giv applikationen scopet **`charge-transactions`** (læse opladninger). Integrationen skal
  ikke bruge andet.
- Monta anbefaler én applikation pr. formål, fx en der hedder *Home Assistant*.
- **Client secret vises kun én gang**, når applikationen oprettes. Kopiér den direkte ind i Home
  Assistant (trin 4). Har du mistet den, så brug **Reset** på applikationen hos Monta og indtast
  den nye secret i Home Assistant (se [afsnit 7](#7-hvis-noget-går-galt)).

> **Hold din secret privat.** Indtast kun Client ID og Client secret i Home Assistants
> formular. Læg dem ikke i YAML, i et GitHub-issue, på et skærmbillede eller i en chat.

## 3. Installér integrationen med HACS

1. Åbn **HACS** i Home Assistant.
2. Vælg menuen **⋮** øverst til højre → **Custom repositories**.
3. Indtast `https://github.com/phiko-misc/ha-norlys`, vælg typen **Integration**, og klik
   **Add**.
4. Søg efter **Norlys Charging** i HACS, åbn den, og klik **Download**.
5. Genstart Home Assistant: **Indstillinger → System → Genstart**.

## 4. Tilføj integrationen

**Indstillinger → Enheder & tjenester → Tilføj integration**, og søg efter **Norlys**.

![Søg efter Norlys under Tilføj integration](images/guide/01-add-integration.png)

**Connect the Monta Public API:** indsæt **Client ID** og **Client secret** fra Monta, og klik
**Submit**. Integrationen tjekker dem hos Monta med det samme.

![Formularen til Client ID og Client secret](images/guide/02-credentials.png)

**Subscription terms:** indtast vilkårene fra din aftale med Norlys.

| Felt | Hvad du skriver |
|---|---|
| Plan name | Et navn, kun til visning, fx *Oplad Ude 15*. |
| Included kWh per calendar month | De kWh, der er i din pakke, fx 250. |
| Subscription price per month (DKK) | Månedsprisen, fx 499. |
| Valid from month (YYYY-MM) | Den første måned, vilkårene gælder for. Vælg den måned, abonnementet startede, hvis ældre opladninger skal med i beregningen. |
| All public charging on this Monta account is covered by the subscription | Slå til, hvis dit Norlys-abonnement dækker al offentlig opladning på denne Monta-konto. Ellers beregnes hverken pakke eller ekstraudgift. |

![Formularen med abonnementsvilkår](images/guide/03-terms.png)

Klik **Submit**. Home Assistant spørger derefter om enhedsnavn og område; du kan bare klikke
**Skip and finish** (Spring over og afslut).

![Navn og område](images/guide/04-done.png)

Integrationen henter nu din ladehistorik i baggrunden. Sensoren **History import** viser,
hvor langt den er. Energitillægget hentes automatisk fra norlys.dk.

## 5. Daglig brug

### Integrationen og dens sensorer

**Indstillinger → Enheder & tjenester → Norlys Charging** viser integrationen. **Tandhjulet ⚙**
på dens række åbner indstillingerne (afsnit 6).

![Integrationens side](images/guide/05-integration-page.png)

Klik på enheden **Norlys Charging** for at se sensorerne: opladte kWh denne måned, brugte og
resterende pakke-kWh, overforbrug, energitillæg, ekstraudgift og det samlede skøn for denne og
sidste måned. Du kan sætte dem på et dashboard som alle andre sensorer. En værdi, der endnu ikke
kan beregnes, vises som *Unknown* (ukendt), aldrig som 0.

![Enheden med sensorer](images/guide/11-device.png)

### Få besked, når pakken er ved at være brugt

Du kan få en besked på telefonen, når det meste af månedens pakke-kWh er brugt, og igen når de
alle er brugt, og du begynder at betale ekstra.

1. Tryk på knappen, og derefter på **Forhåndsvis** og **Importér blueprint**:

   [![Import blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fphiko-misc%2Fha-norlys%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fnorlys_public_charging%2Fpackage_usage.yaml)
2. Gå til **Indstillinger → Automationer & scener → Blueprints**, og tryk på **Norlys Charging -
   package usage**.
3. Vælg sensoren **Package kWh remaining**, grænsen under **Limit** (f.eks. **80 %**) og din
   telefon. Telefonen skal have Home Assistant-appen.
4. Vil du have beskeden på dansk, så skriv f.eks. dette under **Message**:

   ```text
   {{ used_percent }} % af månedens ladepakke er brugt ({{ used_kwh }} af {{ included_kwh }} kWh).
   ```
5. Tryk **Gem**, og giv automationen et navn, f.eks. *Ladepakke 80 %*.
6. Gentag trin 2–5 med grænsen **100 %** for at få besked, når pakken er brugt op.

Hver automation sender højst én besked om måneden. Beskeden kommer, når Monta har registreret
opladningen, så den kan komme et stykke tid efter, at du er færdig med at lade.

### Historikpanelet

**Norlys Charging** i sidemenuen (kun for administratorer) åbner panelet. Oversigten viser
denne måned, synkroniseringsstatus og en tabel over alle måneder.

![Panelets oversigt](images/guide/12-panel-overview.png)

Klik på en måned for at se dens beregning og hver enkelt opladning. Her kan du:

- se, hvordan pakken er brugt, og hvornår den slap op;
- se energitillægget med sats og hvor satsen kommer fra;
- markere en opladning som **Not covered** (ikke dækket) under *Package coverage*, fx
  opladning som dit abonnement ikke dækker;
- hente måneden som CSV (**CSV for Danish Excel** åbner direkte i et dansk Excel).

![En måned i panelet](images/guide/13-panel-month.png)

> Tallene er et **budgetskøn**. Fakturaen fra Norlys er altid afgørende.

## 6. Ændr indstillinger

**Indstillinger → Enheder & tjenester → Norlys Charging → ⚙ (Konfigurér)** åbner en menu
med fire punkter. Ændringer gælder med det samme uden genstart og bliver logget.

![Indstillingsmenuen](images/guide/06-options-menu.png)

Måneder skrives altid som `ÅÅÅÅ-MM`, fx `2026-11`. Beløb kan skrives med komma eller punktum.

### 6.1 Energitillæg for en måned (*Energy surcharge for a month*)

Det skal du som regel **ikke bruge**: integrationen henter det energitillæg, Norlys
offentliggør på norlys.dk, én gang i døgnet. Den indeværende måned har ingen sats, før Norlys
offentliggør den (som regel først i den følgende måned). Indtil da vises energitillæg og total
som *Unknown*.

Brug formularen til at:

- indtaste et **budgetskøn** for den indeværende måned, så du får et samlet skøn, før Norlys
  offentliggør satsen;
- indtaste en sats selv, hvis importen er slået fra;
- fjerne en sats (slå **Remove the rate for this month** til).

Sådan gør du:

1. Vælg **Energy surcharge for a month**. Øverst i formularen står de gemte satser.
2. Skriv **Month**, fx `2026-12`.
3. Skriv **Rate (DKK per kWh)** inklusive moms, fx `1,35`.
4. Vælg **Published** (den sats Norlys har offentliggjort) eller **Budget estimate** (dit eget
   skøn).
5. Valgfrit: **Source** (kilde), fx hvor du fandt satsen.
6. Klik **Submit**.

![Formularen til energitillæg](images/guide/07-surcharge.png)

Godt at vide:

- En sats gælder altid kun for **én** måned. Sidste måneds sats bliver aldrig brugt i en ny
  måned.
- Et *Budget estimate* bliver automatisk erstattet af Norlys' sats, når den offentliggøres.
- En sats, du selv gemmer som *Published*, bliver aldrig overskrevet af importen. Afviger den
  fra Norlys' sats, kommer der en meddelelse under **Indstillinger → Reparationer**.
- Fjerner du en sats, som Norlys har offentliggjort, udfylder importen den igen dagen efter.
  Slå importen fra under *Synchronisation*, hvis du selv vil styre satserne.

### 6.2 Gebyrer og faktura for en måned (*Fees and invoice for a month*)

Brug den, når din faktura fra Norlys har gebyrer, eller når du vil sammenligne skønnet med den
rigtige faktura.

1. Vælg **Fees and invoice for a month**.
2. Skriv **Month**.
3. **Separately stated fees (DKK):** kun gebyrer, der står særskilt på fakturaen, fx et
   betalingsgebyr. De lægges til ekstraudgiften.
4. **Invoiced amount (DKK):** totalen på fakturaen. Den bruges kun til sammenligning.
5. Slå **Confirmed against the actual invoice** til, når du har tjekket beløbet mod fakturaen.
   Indtil da vises det ikke som bekræftet.
6. Valgfrit: **Note** (bemærkning).
7. Klik **Submit**.

Vil du rydde en måned igen, så skriv måneden og slå **Remove the saved values for this month**
til.

![Formularen til gebyrer og faktura](images/guide/08-fees.png)

### 6.3 Synkronisering (*Synchronisation*)

Standardværdierne passer til de fleste.

| Indstilling | Standard | Hvad den gør |
|---|---|---|
| Polling interval (minutes) | 15 | Hvor ofte nye opladninger hentes fra Monta (15–180). |
| Own request budget per minute | 3 | Højst så mange forespørgsler til Monta pr. minut (1–6). Monta tillader 10 pr. minut for alle dine API-applikationer tilsammen; hold den lav, hvis andre integrationer bruger samme Monta-konto. |
| Show data as stale after (hours) | 3 | Efter så lang tid uden en vellykket synkronisering markeres data som forældede (1–72). |
| Days between full checks | 30 | Hvor ofte hele historikken tjekkes igen for sene ændringer (7–365). |
| Import the energy surcharge from norlys.dk | til | Henter månedens satser fra norlys.dk én gang i døgnet. |

![Formularen til synkronisering](images/guide/09-sync.png)

### 6.4 Abonnementsvilkår fra en måned (*Subscription terms from a month*)

Brug den, når dit abonnement ændrer sig: ny pris, en anden pakke eller et nyt abonnement.

1. Vælg **Subscription terms from a month**. Øverst i formularen står de gemte perioder.
2. Skriv det nye **Plan name**, **Included kWh per calendar month** og **Subscription price per
   month (DKK)**.
3. Valgfrit: **Fixed fees per month (DKK)**, kun hvis fakturaen hver måned viser et fast gebyr
   særskilt.
4. **Valid from month (YYYY-MM):** den første hele måned med de nye vilkår. Tidligere måneder
   beholder deres vilkår. Der beregnes ikke pro rata ved skift midt i en måned.
5. Lad **All public charging on this Monta account is covered by the subscription** være slået
   til, hvis det stadig gælder.
6. Er måneden allerede startet eller slut, så slå også **I confirm that this changes a month
   that has already started or ended** til.
7. Valgfrit: **Note**, og klik så **Submit**.

![Formularen til nye abonnementsvilkår](images/guide/10-terms-from.png)

## 7. Hvis noget går galt

| Det ser du | Det gør du |
|---|---|
| *Monta rejected the client ID or client secret* | Tjek, at du har kopieret begge værdier helt. Er din secret væk, så brug **Reset** på applikationen hos Monta. |
| *The API application lacks the scope charge-transactions* | Giv applikationen scopet `charge-transactions` hos Monta, og prøv igen. |
| Home Assistant beder dig godkende igen | Din secret er nulstillet eller tilbagekaldt. Indtast den nye secret i den formular, der kommer frem. |
| Du vil bruge nye nøgler | **Indstillinger → Enheder & tjenester → Norlys Charging → ⋮ → Genkonfigurér**. De skal høre til samme Monta-konto. |
| Reparation *Energy surcharge could not be imported* | norlys.dk kunne ikke nås, eller siden er ændret. Intet er ændret; indtast satsen selv (6.1), eller vent på næste forsøg. |
| Reparation *Energy surcharge differs from Norlys* | En sats, du har indtastet, afviger fra Norlys'. Gem Norlys' sats (6.1), hvis den er den rigtige. |
| En værdi viser *Unknown* | Der mangler noget til beregningen, som regel månedens energitillæg. Sensoren *Calculation status* fortæller hvorfor. |

Flere detaljer: [README](../README.md) (på engelsk), afsnittet *Diagnostics and
troubleshooting*.
