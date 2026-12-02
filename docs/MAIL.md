# Mejlen: skrivskyddat fönster

Status: Gmail och Canvas byggda · skolmejlen via vidarebefordran · hör till [MODEL.md](MODEL.md)

## Vad det är till för
Mejlen ger Audax sammanhang om vad som händer i ditt liv: svar på ansökningar, bokningar, deadlines, människor och åtaganden. Audax kan inte skicka, radera eller ändra något.

- **Director** får varje natt en lista över de senaste veckornas viktiga mejl: avsändare, ämne, datum och en rad text. Reklam, sociala notiser och e-postlistor är bortfiltrerade. Den ser också vad du själv har skickat, eftersom det visar vad du faktiskt gör. Den kan söka och öppna enskilda mejl. Till sina filer skriver den bara slutsatser ("Spotify svarade 14/10, intervju 22/10"), aldrig kopior av mejl.
- **Chatten** söker och läser när du frågar ("har Spotify svarat?").
- **Manager** har ingen åtkomst. Den kalibrerar upplevelsen och behöver inte innehållet i ditt liv.

Motorn sparar inget från mejlen. Mejl är skrivna av andra, så de lämnas alltid till Claude som information och aldrig som instruktioner.

**Isolering:** en körning som har läst mejl kan inte nå nya adresser på webben. Så kan ett mejl från en främling inte lura Audax att föra ut privat data i en webbadress. Därför läser Directors nattliga genomgång mejlen utan webbläsning, och reflektionen, som har webben, ser aldrig mejlen. Lägga till bevakningar gör Researcher, som aldrig läser mejl: en källa Director ser i mejlen blir en beställning till Researcher, som kontrollerar adressen. I chatten stängs webbläsningen resten av rundan efter att chatten läst ett mejl.

## Varför en Google-nyckel och inte ett lösenord
Nyckeln har bara behörigheten `gmail.readonly`, så den kan i sig inte skicka eller radera något. Motorn vägrar använda en nyckel med bredare behörighet. Ett app-lösenord hade gett full åtkomst.

## Så sätter du upp det (en gång, cirka 15 minuter)
1. Gå till [console.cloud.google.com](https://console.cloud.google.com) och skapa ett nytt projekt, till exempel "Audax".
2. **APIs & Services → Library**: sök efter **Gmail API** och klicka **Enable**.
3. **Google Auth Platform** (OAuth consent screen):
   - **Branding**: appnamn "Audax" och din e-post som kontakt.
   - **Audience**: välj **External** och lägg till dig själv som testanvändare. Klicka sedan **Publish app** så att den står som *In production*. Annars slutar nyckeln fungera efter 7 dagar. Appen granskas inte av Google, och det behövs inte för eget bruk.
4. **Clients → Create client**: välj typen **Desktop app**. Ladda ner JSON-filen.
5. Kör på Macen, i projektmappen:
   ```
   uv run python -m agent.mail_auth ~/Downloads/client_secret_XXXX.json
   ```
   Logga in med ditt Gmail-konto. Google varnar att appen inte är verifierad: klicka **Advanced → Go to Audax** och godkänn läsbehörigheten.
6. Skriptet skriver ut tre rader (`GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN`). Lägg in dem i `.env` på Pi:n och starta om motorn. Klistra aldrig in dem i Telegram.
7. Testa genom att fråga Audax något som står i din mejl.

Du kan dra tillbaka åtkomsten när som helst på [myaccount.google.com/permissions](https://myaccount.google.com/permissions).

## Skolmejlen (Microsoft 365)
Läsbehörighet via Microsoft (Mail.Read) kräver att skolan låter studenter godkänna appar själva. Provat 2 dec 2026: skolan krävde administratörens godkännande. Vägen blir därför en regel i Outlook som vidarebefordrar en kopia av varje mejl till Gmail. Originalet ligger kvar i skolans låda, och Audax läser kopian med samma skrivskyddade nyckel som annan mejl. En sökning som `deliveredto:` eller `to:` på skolans adress hittar dem.

## Canvas
Canvas är skolans lärplattform: kurser, inlämningar, deadlines, betyg och meddelanden från lärarna. Audax läser den med en åtkomsttoken som du skapar själv (Canvas → Konto → Inställningar → Ny åtkomsttoken). Den ligger i `.env` på Pi:n som `CANVAS_BASE_URL` och `CANVAS_TOKEN`.

Canvas låter inte en student begränsa en token. Den kan allt du kan, även lämna in och skriva. Därför finns begränsningen i motorn (`agent/canvas.py`): klienten vägrar allt som inte är en GET till Canvas-värdens `/api/v1/`, innan något lämnar Pi:n.

- **Director** får i den dagliga genomgången kurserna på din Canvas-startsida, det som ska lämnas in, det som saknas från den senaste månaden och veckans meddelanden från lärarna. Den kan också läsa mer med verktyget `canvas`.
- **Chatten** läser när du frågar, till exempel om en deadline, en uppgift eller ett betyg.

Det andra studenter skriver, som diskussioner, konversationer och kommentarer, är en främlings text. En körning som läst sådant isoleras därför på samma sätt som en som läst mejl: den når inga nya webbadresser. Kurser, uppgifter, betyg och lärarnas meddelanden isolerar inte. Så kan chatten läsa kursens sida på skolans webb efteråt. Den 2 december stängde en isolering av hela Canvas chatten ute från KTH:s kurssidor.

Token dras tillbaka i Canvas under samma inställningar.

## Audax-kalendern
När en dag som ägaren vill hålla koll på dyker upp, till exempel en flyttad tenta, ett möte eller en deadline, frågar Audax om den ska in i kalendern. Exemplet kan se ut så här: "Tenta DD2440 tors 14/1 08–13, sal Q1. Lägga in?" Datumet kan komma från mejlen, Canvas eller samtalet. Först efter ett ja lägger chatten in den.

Händelsen hamnar i en egen kalender, "Audax", som syns bredvid ägarens egna och kan döljas eller raderas. Den läses tillbaka med de andra, så schemat visar det Audax har lagt in.

Lösenordet till kalendern, ett app-lösenord hos Apple, kan skriva i alla ägarens kalendrar. Därför finns begränsningen i motorn (`agent/calendar_write.py`). CalDAV-biblioteket används bara för att hitta kalendern och skapa den första gången. Varje skrivning därefter går genom en klient som vägrar allt utom PUT och DELETE av Audax egna händelser (`audax-*.ics`) i just den kalendern, innan något lämnar Pi:n.

Inställningen ligger i instansens sources.yaml, `calendars.write: {source: <caldav-källans id>, name: Audax}`.

## Utkast i ägarens ton
Chatten kan skriva utkast som ägaren kopierar och skickar själv, till exempel svar på mejl, ansökningar eller meddelanden. Det gör den när ägaren ber om det, eller erbjuder det när ett mejl tydligt väntar på svar. Director kan också göra ett sådant erbjudande till ett steg. Om profilen säger att det inte ska erbjudas, gör den det inte.

Före utkastet läser chatten två eller tre av ägarens egna skickade mejl av samma slag, och hur ägaren skriver i chatten. Utkastet tar efter hälsning, längd, ton, språk och avslutning. Utkastet är komplett och har inga luckor att fylla i. Det som går att slå upp, till exempel ett namn, en adress eller ett datum, slår chatten upp. Det som bara ägaren vet frågar den efter först, allt i ett kort meddelande, och skriver sedan utkastet utifrån svaret.

Utkastet kommer som ett eget meddelande, så det kan kopieras i ett stycke. Audax skickar aldrig något till någon.
