# Träningen: pass som passar i dag

Status: koppling, mått och passlogg byggda 24 dec 2026, läsningen provad mot riktig data · långsiktig plan och veckogenomgång är nästa steg · hör till [MODEL.md](MODEL.md)

## Vad det är till för
Ägaren ber om ett pass i chatten. Audax väger ihop vad klockan har mätt, vad ägaren säger om kroppen, målet och kalendern, och föreslår ett pass med övningar, set, reps och vila. Efteråt berättar ägaren hur det gick, och det blir underlag för nästa.

Det ägaren känner väger tyngre än alla siffror. Audax planerar inte igenom smärta och ställer inga diagnoser.

Hur ett pass planeras står i [agent/prompts/training.md](../agent/prompts/training.md). Texten kommer med översikten när verktyget används, så chattens egna instruktioner bara har en rad om träning.

## De fem måtten
Appens egna poäng, readiness och cardio load, finns inte i Googles API (kontrollerat mot API-beskrivningen v4 och v4beta 24 dec 2026). Motorn räknar därför egna ur samma underlag ([agent/training.py](../agent/training.py)). De är uppskattningar och presenteras så.

| Mått | Hur det räknas |
|---|---|
| **Belastning** | TRIMP: varje minut vägs efter hur hög pulsen är mellan vilopuls och maxpuls. Lugna minuter räknas bara i ett inspelat pass. De senaste sju dagarna jämförs med en vanlig vecka under de fyra före. Dagar utan klocka räknas inte som noll |
| **Ansträngning** | hur jobbigt passet kändes (1–10) gånger minuterna. Den fångar styrka, som pulsen missar |
| **Återhämtning** | HRV (45 %), vilopuls (25 %) och sömn (30 %) mot de 28 senaste uppmätta nätterna (högst 60 dagar bakåt, så att luckor i datan inte ger en för smal jämförelse). 50 är som vanligt. Vikterna är våra, för Google visar inte sina |
| **Sömn** | senaste natten, veckan och de fyra veckorna före |
| **Riktning** | VO2 max och vilopuls per månad |

Avvikande andningsfrekvens eller hudtemperatur tas upp som en anledning att fråga hur ägaren mår.

**Anpassning till appen.** Ägaren kan berätta vad appen visar. Efter tre dagars cardio load och fem dagars readiness flyttas vår skala mot appens. Cardio load jämförs bara för dagar som är slut.

**Maxpuls.** Vet ägaren sin maxpuls sparas den. Annars används toppen av klockans högsta pulszon om den är rimlig, och i sista hand 190. Audax säger att den är antagen.

## Historiken
Ägaren kan fråga vad hen har tränat och hur ett visst pass gick. Klockans pass hämtas från Google Health när frågan ställs, även från tiden före Audax, och visas ihop med ägarens egen logg.

- **En period** visar antal pass och minuter per månad och varje pass för sig. En sökning på till exempel "knäböj" följer en övning, men bara så långt som ägaren har loggat den: klockan vet inte vilka övningar ett styrkepass innehöll.
- **Ett pass** visar pulsen genom passet, tid i pulszoner, kalorier, varvtider och ägarens ord, bredvid de fem senaste av samma slag.

## Platserna
Ägaren kan berätta var hen tränar och vad som finns där, med vikter. Listan sparas i `training_places` och visas i översikten, så "gympass på utegymmet" räcker. Passet använder bara det som finns på platsen. Är vikterna fasta ökas svårigheten med fler reps, långsammare lyft eller kortare vila. En rättelse ersätter hela listan.

## Vem som ser vad
- Bara **chatten** läser hälsodatan, och bara när ägaren frågar. Nattkörningarna har inte verktyget. Det som sägs i samtalet läser de däremot, som allt annat i chatten.
- Mätvärdena sparas inte i databasen och utelämnas ur körningens sparade förlopp. Claude Code har egna sessionsfiler på maskinen, där de kan finnas kvar.
- Det ägaren berättar sparas i tabellen `training_log`: pass, och appens värden med vår siffra för samma dag. Platserna ligger i `training_places`.
- Klienten vägrar allt som inte är en läsning av ägarens egna datapunkter, och motorn vägrar en nyckel med andra rättigheter än de tre läsrättigheterna.

## Så sätter du upp det (en gång)
1. Öppna Audax-projektet på [console.cloud.google.com](https://console.cloud.google.com), samma som för Gmail ([MAIL.md](MAIL.md)). Har du inget: skapa ett och följ steg 3 och 4 där.
2. **APIs & Services → Library**: sök efter **Google Health API** och klicka **Enable**.
3. **Google Auth Platform → Data Access**: lägg till `googlehealth.activity_and_fitness.readonly`, `googlehealth.health_metrics_and_measurements.readonly` och `googlehealth.sleep.readonly`. Appen ska stå som *In production* under **Audience**, annars slutar nyckeln fungera efter 7 dagar.
4. Kör på datorn, i projektmappen, med samma JSON-fil som för Gmail:
   ```
   uv run python -m agent.health_auth ~/Downloads/client_secret_XXXX.json
   ```
   Logga in med det Google-konto som Fitbit är kopplad till, och kryssa i alla tre rutorna.
5. Skriptet skriver ut ett kommando som lägger krypteringsnyckeln i en egen fil på Pi:n, och tre rader till `.env`. Enklast är att låta ett skript lägga in allt. Kör det på datorn och klistra in raderna när det ber om dem:
   ```
   uv run python -m agent.health_install
   ```
   Starta sedan om motorn. Klistra aldrig in raderna i Telegram.
6. Fråga Audax: "hur ser min återhämtning ut?"

För en väns instans läggs nyckeln i `health.key` i vännens egen mapp (`AUDAX_HOME`). `HEALTH_KEY_FILE` pekar ut en annan plats.

Krypteringen skyddar om `.env` kommer på avvägar. Den skyddar inte mot någon som redan har tillgång till kontot på Pi:n, för där ligger båda filerna.

Åtkomsten dras tillbaka på [myaccount.google.com/permissions](https://myaccount.google.com/permissions).
