# Eindrapport: Social Schools voor Home Assistant 0.3.0

Datum: 2026-11-28. Branch `claude/great-curie-6l0q11`, pull request naar `main`.
Eerdere rapporten: [`EINDRAPPORT.md`](EINDRAPPORT.md) (0.1.0) en
[`EINDRAPPORT-0.2.1.md`](EINDRAPPORT-0.2.1.md) (0.2.1 en 0.2.2).

## Afwijkingen van het vaste contract (punt 5 en 6)

**Geen.** Het pad van de view, de aanmelding, de maten, de 404-gevallen, de stroom (cache,
ophalen, één keer opnieuw ophalen na `MediaExpired`, beide maten in één keer), de grens van drie
downloads, de headers, de foutcodes met lege body, de cache, de eenmalige registratie, de
manifest-afhankelijkheid en het attribuut `fotos` zijn gebouwd zoals beschreven. Waar het brief
ruimte liet, heb ik het zo ingevuld:

- **`index` is de plek in `media[]`, ook als er items worden overgeslagen.** Het brief vraagt
  twee dingen die kunnen botsen: items zonder naam of die geen object zijn overslaan "zoals nu",
  én de index gelijk houden aan de plek in `media[]`. Daarom heeft elk `Media`-item een extra
  veld `index` met zijn plek in de API-lijst. De view zoekt op dat veld; een overgeslagen item
  verschuift de rest dus niet.
- **"48 MB", "25 MB" en "8 MB" zijn MiB** (48 × 1 048 576 bytes enzovoort), zoals de bestaande
  grenzen in `const.py`. "200 items" telt afbeeldingen: één foto in één maat is één item.
- **Foutantwoorden hebben ook `Cache-Control: no-store`**, zodat een browser een tijdelijke 404
  of 502 niet bewaart. Statuscodes en de lege body zijn zoals afgesproken.
- **Een sensor zonder enig bericht heeft geen attributen**, zoals voorheen, dus ook geen `fotos`.
  Zodra er een bericht is, staat `fotos` er altijd, ook leeg.
- **Een `pad` dat niet past op het patroon van de kaart komt niet in de lijst.** Dat gebeurt
  alleen bij een vreemd entry-id; de ULID's van Home Assistant passen altijd (zie het voorbeeld).
- **Opnieuw ophalen na een verlopen adres.** Per foto gebeurt dat hooguit één keer, zoals
  afgesproken. Het opnieuw opgehaalde bericht geldt daarna 60 seconden voor alle foto's van dat
  bericht. Een pagina met zes verlopen foto's kost zo één detailverzoek in plaats van zes.
  Geeft het opnieuw opgehaalde bericht precies het adres dat net verliep, dan volgt meteen een
  502, zonder datzelfde adres nog eens op te vragen. Er gaat dus nooit méér dan het contract
  toestaat.
- **De cache herkent het bestand, niet alleen de plek.** De sleutel van een cache-item en van
  een download is de plek (`school_id`, `post_id`, `index`) plus de naam en het opslagpad van het
  bestand, zonder de handtekening. Verdwijnt een foto of komt er een andere op zijn plek, dan
  wordt de oude nooit meer gegeven. Zie [7. Onafhankelijke review](#7-onafhankelijke-review).

## Andere afwijkingen van het brief

- **Punt 3: een eigen sessie in plaats van de gedeelde sessie.** Het brief zegt dat
  `async_get_clientsession` geen cookiepot heeft. In Home Assistant 2026.10.4 klopt dat niet.
  `_async_create_clientsession` maakt een `aiohttp.ClientSession` zonder `cookie_jar`-argument,
  dus met de gewone `CookieJar` van aiohttp. Ik heb dat in de bron gelezen en in een test
  nagekeken (`type(...cookie_jar)` is `CookieJar`). Een cookie die de opslagdienst zet, zou bij
  het volgende verzoek naar die host dan wél meegaan. De foto's gebruiken daarom
  `async_create_clientsession(hass, cookie_jar=aiohttp.DummyCookieJar())`. Die deelt de connector
  met de gedeelde sessie (dus geen extra verbindingen) en wordt losgekoppeld als de entry ontlaadt.
  Een test met een echte aiohttp-sessie laat beide kanten zien: met `DummyCookieJar` gaat er geen
  cookie mee, met een gewone cookiepot wel.
- **Punt 4: een beeld van meer dan 60 megapixel wordt geweigerd (415), niet doorgegeven.** De
  terugval "origineel doorgeven tot 8 MB" geldt voor een beeld dat niet te lezen is. Een
  decompressiebom is wel te lezen, maar te groot. Een klein bestand met een gigantisch beeld zou
  anders de browser van de tablet laten vastlopen. Hetzelfde geldt als Pillow zelf een beeld een
  bom noemt.
- **Punt 1: de probe doet de GET alleen als de regels van de integratie het adres toestaan, en
  volgt geen redirect.** Bij een 3xx meldt hij wel of de integratie het doel zou toestaan. Hij
  drukt twee regels extra af ("Toegestaan door de regels van de integratie" en, bij een redirect,
  "Doorverwijzing naar een adres dat de integratie toestaat"). Ook die bevatten geen adressen.
- **Punt 3: een redirect die Home Assistant zelf tegenhoudt, geeft 404.** De sessies van Home
  Assistant weigeren zelf een redirect naar een loopback-adres (`SSRFRedirectError`), nog voordat
  de integratie het antwoord ziet. Dat telt als `MediaNotAllowed` (404), net als een redirect die
  de eigen regels weigeren, en niet als `MediaUnavailable` (502).

## Samenvatting

| Onderdeel | Uitkomst |
|---|---|
| 1. Probe `--media-vorm` | Gebouwd en getest. De exacte opdracht staat onder [Probe-opdracht](#probe-opdracht). |
| 2. Model | `Media(index, name, url, kind)` en `Post.media`; `attachments` ongewijzigd. |
| 3. Ophalen (`media.py`) | Elke regel uit het brief met een eigen test; adres en host komen in geen enkele melding. |
| 4. Verkleinen (`images.py`) | `klein`/`groot` in één executor-job, rechtop, zonder metadata, met bescherming tegen decompressiebommen, met terugval zonder Pillow. |
| 5. HTTP-view | Volgens het contract; zie hierboven. |
| 6. Attributen | `fotos` op *Laatste bericht* en *Geopend bericht*, niet in de recorder, binnen het budget. |
| 7. Tests | 1410 tests groen (was 1122), waaronder tests voor de vier bevindingen van een onafhankelijke review. |
| 8. Afronding | Versie 0.3.0, README, DESIGN (§19), CHANGELOG. |

## 1. Het attribuut `fotos` en de view

Zo ziet het er echt uit: de uitvoer van de integratie zelf, in de testomgeving, voor een bericht
met twee foto's en een brief, en met een entry-id in de vorm die Home Assistant gebruikt.

```yaml
bijlagen:
- IMG_2031.jpeg
- IMG_2032.jpeg
- brief.pdf
fotos:
- naam: IMG_2031.jpeg
  pad: /api/socialschools/media/01JDQ8V3K7M2X5N9P4R6T1W0YZ/7/103/0
- naam: IMG_2032.jpeg
  pad: /api/socialschools/media/01JDQ8V3K7M2X5N9P4R6T1W0YZ/7/103/1
```

De kaart zet `/klein` of `/groot` achter `pad`:

```text
GET /api/socialschools/media/01JDQ8V3K7M2X5N9P4R6T1W0YZ/7/103/0/klein
→ 200, Content-Type: image/jpeg, Cache-Control: private, max-age=3600,
  X-Content-Type-Options: nosniff  (480×320 uit een foto van 2400×1600)
GET /api/socialschools/media/01JDQ8V3K7M2X5N9P4R6T1W0YZ/7/103/0/groot
→ 200, 1920×1280, uit de cache: samen één download bij de opslagdienst
```

Het adres van de view in het algemeen:

```text
GET /api/socialschools/media/{entry_id}/{school_id}/{post_id}/{index}/{klein|groot}
```

- Aanmelden: met een pad dat Home Assistant ondertekent (websocket `auth/sign_path`,
  `expires: 3600`), of met een bearer-token. Een handtekening geldt voor één pad: niet voor foto 1
  als hij voor foto 0 is gemaakt, en niet voor de andere maat.
- Antwoorden: `200` (de foto), `401` (niet aangemeld), `404` (onbekend, geen foto of een adres
  buiten de regels), `413` (meer dan 25 MiB), `415` (geen JPEG/PNG/GIF/WebP), `502` (storing of
  het adres bleef geweigerd). Fouten hebben een lege body.

**Aandachtspunt voor de kaart.** Home Assistant behandelt elke `401` als een mislukte aanmelding
(ban-middleware, `process_wrong_login`). Het logt dan een waarschuwing en maakt een melding *Login
attempt failed*. Staan `ip_ban_enabled` en `login_attempts_threshold` aan, dan kan het IP-adres
van de tablet zelfs geblokkeerd worden. Dat geldt voor elke view van Home Assistant en staat los
van deze integratie. Een kaart moet dus een nieuw ondertekend pad vragen voordat het oude
verloopt, en een verlopen pad niet blijven gebruiken. De browser bewaart een foto een uur
(`max-age=3600`), net zo lang als een handtekening van 3600 seconden geldig is.

## 2. Pillow

- **In de CI: ja.** `pytest-homeassistant-custom-component` 0.13.375 installeert Home Assistant
  2026.10.4, en die heeft `Pillow==12.3.0` als vaste afhankelijkheid (in zijn
  `requirements.txt`). Lokaal was dat in dezelfde omgeving ook zo. `tests/test_images.py`
  importeert Pillow bovenaan: zonder Pillow zou die testmodule niet laden en zou de CI rood
  worden.
- **`requirements` in de manifest: leeg.** hassfest controleert bij een custom integration alleen
  de vorm van `requirements`. Een pakket dat Home Assistant zelf al heeft, wijst hij juist af
  ("is a dependency of Home Assistant itself and must not be listed in the manifest of a custom
  integration"). Ik heb dat in `script/hassfest/requirements.py` van 2026.10.4 nagelezen.
- **Zonder Pillow** (of als Pillow een beeld niet kan lezen) gaat het origineel van hooguit
  8 MiB ongewijzigd door, voor beide maten, met het type volgens de eerste bytes. Daar zit de
  metadata dan nog in, dus ook een eventuele GPS-positie. Een groter origineel geeft 415. Pillow
  wordt pas geïmporteerd bij het eerste verkleinen. Een test laadt `images.py` in een
  subprocess waarin Pillow en Home Assistant allebei geweigerd worden, en daar wordt een foto
  gewoon doorgegeven. Een andere test zet `PIL` in `sys.modules` op `None`. In de praktijk komt
  dit niet voor, omdat Home Assistant Pillow altijd meebrengt.

## 3. De probe: `--media-vorm`

**Wat hij afdrukt** (na de gewone uitvoer; de waarden zijn een voorbeeld):

```text
Media-vorm: 4 van 20 berichten met media, 9 media-items
Velden van het eerste media-item (media[0]): fileName (str), fullPath (str), id (int)
Schema en host van fullPath: https, opslag.example.net
Queryparameters (alleen namen): se, sig, sp, sr, sv
Nog geldig (minuten): 59 (volgens se)
Toegestaan door de regels van de integratie: ja
GET zonder Authorization en cookies: status 200, Content-Type application/octet-stream, 482113 bytes, type volgens de eerste bytes: jpeg
Ander fullPath in het detail (communityposts/{id}): ja
```

- De telling gaat over de 20 berichten van de feed. De velden komen van `media[0]` van het eerste
  bericht met media; geneste objecten krijgen een eigen regel.
- "De eerste foto" is het eerste media-item waarvan de naam op een foto lijkt, volgens de regel
  van het model: de extensie van de naam, of anders die van het pad in `fullPath`.
- Van `fullPath` alleen het schema en de hostnaam, en van de query alleen de namen. "Nog geldig"
  rekent met `se` (Azure), `Expires` (S3/CloudFront), `exp`, of `X-Amz-Expires` samen met
  `X-Amz-Date`. Een negatief getal betekent dat het adres al verlopen is. Zonder zo'n parameter
  staat er `onbekend`.
- De GET is precies het verzoek van de integratie (`media.async_get_media_once`): alleen
  `User-Agent` en `Accept`, geen `Authorization`, een sessie zonder cookiepot, geen redirects.
  Hij leest hooguit 25 MiB. Valt het adres buiten de regels, dan wordt de GET overgeslagen.
- Bij een fout: alleen de naam van de fout, bijvoorbeeld `mislukt (ClientConnectorError)` of
  `onbekend (ApiError)`. Nooit bestandsnamen, titels, paden, querywaarden of adressen.

**Zo lees je de uitkomst:**

- *Toegestaan door de regels: nee*: dan toont de integratie deze foto's niet. Stuur me dan de
  regels "Schema en host" en "Queryparameters".
- *Nog geldig* ruim boven de 15 minuten van het ophaalinterval: de foto's uit de feed werken
  zonder extra verzoek. Is het korter, dan helpt het opnieuw ophalen na `MediaExpired`, met één
  detailverzoek per bericht.
- *Ander fullPath in het detail: ja*: Social Schools ondertekent bij elk verzoek opnieuw. Dan werkt
  het opnieuw ophalen na een verlopen adres zoals bedoeld. *nee*: dan levert opnieuw ophalen
  hetzelfde adres op, en geeft een verlopen foto van een bericht dat niet meer in de feed staat
  een 502.
- *status 200* met *type jpeg/png/gif/webp*: zo verwacht de integratie het. Een `Content-Type`
  `application/octet-stream` is geen probleem, want het type komt uit de eerste bytes.

### Probe-opdracht

Na de merge, op de NUC (zonder git; de repository wordt in een wegwerpcontainer opgehaald):

```sh
mkdir -p ~/ss-probe
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v ~/ss-probe:/w alpine/git clone --depth 1 https://github.com/HAChoresManager/ha-socialschools.git /w
cd ~/ss-probe && docker run --rm -it --network host -v "$PWD":/w -w /w python:3.12-slim \
  sh -c "pip install -q --root-user-action=ignore --disable-pip-version-check aiohttp && python scripts/probe.py --media-vorm"
cd ~ && rm -rf ~/ss-probe
```

Wil je de probe al vóór de merge draaien, zet dan in de tweede regel
`--branch claude/great-curie-6l0q11` direct na `--depth 1`. De rest blijft gelijk.

De probe vraagt e-mail en wachtwoord. Voor de foto's zijn de regels vanaf `Media-vorm:` nodig;
daar staan geen namen en geen adressen in, alleen de hostnaam van de opslag.

## 4. Hoe het werkt

- **Model** (`models.py`): `Media(index, name, url, kind)`, met `url` verborgen in `repr()`.
  `url` is alleen gevuld als het adres door de regels van `media.py` komt, anders `""`. `kind`
  is `image` voor `.jpg`, `.jpeg`, `.png`, `.gif` en `.webp` (hoofdletters maken niet uit).
  Heeft de naam geen bruikbare extensie, dan beslist de extensie van het pad van `fullPath`.
- **Ophalen** (`media.py`, een protocolmodule zonder Home Assistant):
  - Regels: alleen `https`, geen gebruikersnaam of wachtwoord, alleen poort 443, een gewone
    openbare hostnaam. Dus geen IP-adres, geen `localhost`, geen naam van één label en geen
    `.local`, `.lan`, `.internal`, `.home` of `.home.arpa`. Ook `127.1` en `0x7f.1` worden
    geweigerd: het laatste label moet een echte TLD zijn.
  - Het adres wordt byte voor byte verstuurd zoals de API het gaf, dus de handtekening blijft
    geldig.
  - Redirects volgt de integratie zelf, hooguit drie, en elk nieuw adres moet aan dezelfde regels
    voldoen.
  - Status: 200 is de foto (hooguit 25 MiB); 401, 403, 404 en 410 betekenen `MediaExpired`;
    al het andere is `MediaUnavailable`.
  - Het type komt uit de eerste bytes. Een aiohttp-fout houdt alleen haar klassenaam over, omdat
    de tekst van aiohttp de host noemt.
- **Verkleinen** (`images.py`): Pillow pas bij gebruik, in een executor-job. Er wordt alleen
  de decoder van het herkende type gebruikt. JPEG krijgt `draft()`: een foto van 4000×3000 wordt
  gedecodeerd op 2000×1500. Daarna rechtop volgens de EXIF-gegevens, de grootste maat eerst en de
  kleine uit de grote. `image.info` wordt leeggemaakt vóór het opslaan; Pillow zou anders een
  JPEG-commentaar en een PNG-kleurprofiel meenemen.
- **View en cache** (`photos.py`): eenmalig geregistreerd in `async_setup`. Elke download is een
  achtergrondtaak van de entry, dus bij het ontladen wordt hij gestopt (de wachtende browser
  krijgt dan een 502).
- **Privacy**: het adres staat nergens buiten de integratie. De tests zoeken het adres, de host
  en de signatuur in alle toestanden, het log (ook op debugniveau) en de diagnostiek, na geslaagde
  en na mislukte downloads. Wie in Home Assistant aangemeld is en het dashboard mag zien, ziet de
  foto's; dat staat ook in het hoofdstuk Privacy van de README.

## 5. Tests

Synthetische gegevens; adressen op `cdn.example.test` met de marker `private-`.

- **Model** (`tests/test_models.py`):
  - foto's en andere bestanden, hoofdletters in de extensie, de extensie alleen in het pad;
  - items zonder naam (overgeslagen) en zonder bruikbaar adres (`url=""`);
  - de index blijft die van de API;
  - `repr(Post)` bevat het adres niet;
  - adressen die de regels breken.
- **`media.py`** (`tests/test_media.py`):
  - geweigerd: http, IP-adressen (ook `127.1`, `0x7f.1` en IPv6), lokale namen, gebruikersnaam
    of wachtwoord, een andere poort;
  - geen `Authorization` en geen cookies in het verzoek, ook met een echte aiohttp-sessie, plus de
    controleproef met een gewone cookiepot;
  - een redirect naar een verboden adres wordt geweigerd en nooit opgevraagd; meer dan drie
    redirects geeft een fout;
  - te groot, ook vóór het lezen via `Content-Length`;
  - verlopen (401, 403, 404, 410);
  - het type uit de eerste bytes bij `application/octet-stream`, en een bestand dat geen
    afbeelding is;
  - time-out en netwerkfouten zonder host in de melding.
- **Verkleinen** (`tests/test_images.py`):
  - liggend, staand en vierkant; de EXIF-oriëntatie toegepast (oriëntatie 6 en 8);
  - geen EXIF (ook geen GPS), ICC-profiel of commentaar in het resultaat;
  - niet vergroten;
  - een PNG met doorzichtigheid blijft PNG; een ondoorzichtige PNG wordt JPEG;
  - GIF: het eerste beeld, op wit; WebP; 16-bit grijs;
  - `draft()`; de grens van 60 megapixel en de eigen bomcontrole van Pillow;
  - een onleesbaar beeld; het pad zonder Pillow.
- **View en cache** (`tests/test_photos.py`):
  - zonder aanmelding 401; met een ondertekend pad (via `auth/sign_path` over de websocket) 200;
  - een handtekening voor foto 0 werkt niet voor foto 1 en niet voor de andere maat;
  - onbekende entry, school, bericht, index en maat geven 404, net als een entry van een ander
    domein en paden buiten de route;
  - een verlopen adres leidt tot precies één detailverzoek en dan 200; een tweede verlopen adres
    geeft 502;
  - klein en groot samen kosten één download, ook tegelijk gevraagd;
  - hooguit drie downloads tegelijk;
  - 413, 415, 404 bij een verboden redirect en 502, steeds met een lege body;
  - de cache houdt zich aan zijn grenzen; na ontladen 404, en een download die dan nog liep
    geeft 502;
  - een geopend bericht buiten de feed.
- **Sensoren**:
  - `fotos` staat erop, ook leeg;
  - `pad` past op het patroon van de kaart;
  - het attribuutbudget: eerst `bijlagen`, dan `fotos`; bij het geopende bericht eerst de tekst.
- **`fullPath` nergens in de toestanden**: de bestaande test `"fullPath" not in everything`
  (`tests/test_sensor.py`) zoekt nu ook naar het adres zelf.
- **Diagnostiek en log** bevatten geen adres en geen host (`tests/test_photos.py`).
- **Alleen lezen**: de bestaande test op alleen GET-verzoeken naar de vier paden blijft
  ongewijzigd groen, en `test_allowed_paths_are_exactly_the_read_endpoints` ook. Een nieuwe test
  controleert dat dat zo blijft tijdens foto-downloads en opnieuw ophalen, en dat de verzoeken
  naar de opslag geen token, cookie of schoolheader dragen.
- **Probe** (`tests/test_probe.py`):
  - alleen vormen in de uitvoer, zonder bestandsnamen, paden of querywaarden;
  - de geldigheid per soort parameter;
  - de GET zonder token en cookies (ook bij 403, te groot, redirect of netwerkfout);
  - de vergelijking met het detail;
  - de koppeling met de rest van de probe.
- **Zuiverheid** (`tests/test_pure_modules.py`): `media` staat in de lijst met protocolmodules.
  `images` importeert geen Home Assistant en Pillow alleen binnen een functie.

## 6. Afronding

- Versie 0.3.0 in `manifest.json` en `const.py`. `"dependencies": ["http"]` staat in de
  manifest (hassfest eist dat voor de import uit `homeassistant.components.http`); `requirements`
  blijft leeg.
- README: de introductie, de opslagtabel, de attributentabellen, een nieuw hoofdstuk
  *Foto's in je dashboard*, de probe, het gedrag bij storingen, de beperkingen en het hoofdstuk
  Privacy.
- `docs/DESIGN.md`: §1, §2, §3, §7, §10, §12, §13, §15 en de nieuwe §19. Ook de CHANGELOG is
  bijgewerkt.
- CI: `media.py` en `images.py` zijn toegevoegd aan de compileerstap met Python 3.12.
- Lokaal getest op dezelfde Python als de CI:
  - Python 3.14.6 met Home Assistant 2026.10.4, pytest-homeassistant-custom-component 0.13.375
    en Pillow 12.3.0: **1410 tests geslaagd** (was 1122), parallel en ook achter elkaar zoals in
    de CI;
  - `ruff check` schoon, en `ruff format --check` schoon op de code;
  - Python 3.12.3: `py_compile` van de pure modules, `images.py`, de probe en
    `scripts/release.py` slaagt, net als `scripts/probe.py --check` met alleen aiohttp;
  - `scripts/release.py` vindt de sectie `0.3.0` in de CHANGELOG.
- **CI op de pull request is groen.** hassfest en HACS slagen, CodeQL ook. De job `tests`
  draait Python 3.12.16 en 3.14.10 en slaagt helemaal: de compileerstap met Python 3.12 (nu ook
  `media.py` en `images.py`), `probe.py --check` met alleen aiohttp, `ruff check` en
  **1410 tests**, net als lokaal. Omdat `tests/test_images.py` Pillow bovenaan importeert, laat
  dat ook zien dat Pillow daar beschikbaar was.
- Na de merge maakt de bestaande workflow de tag `v0.3.0` en de release; daarna bijwerken via HACS.

## 7. Onafhankelijke review

Nadat de code af was, heb ik een aparte reviewer (zonder mijn conclusies) naar de foto-code
laten kijken. Die vond vier echte fouten; ik heb ze alle vier zelf nagespeeld, gerepareerd en met
tests vastgelegd. Op de code van vóór de reparatie falen die tests (19 stuks), daarna slagen ze.

1. **Een verwijderde foto bleef verschijnen** (privacy). De cache gebruikte alleen de plek
   (`school`, `bericht`, `index`) als sleutel. Haalde de leerkracht foto A weg (bijvoorbeeld
   omdat er geen toestemming was), dan schoof foto B naar plek 0, maar gaf de view voor
   `.../0/klein` nog steeds A uit het geheugen. Doordat elk gebruik een cache-item vooraan zet,
   bleef dat zo tot een herstart. Nu horen de naam en het opslagpad van het bestand bij de
   sleutel (`_identity`), ook bij een lopende download. Bij een geslaagde download verdwijnen de
   beelden van een ander bestand op dezelfde plek uit het geheugen. De identiteit bevat een deel
   van het adres en komt daarom niet in de logregels.
2. **Een misvormd `fullPath` kon een bericht of de hele feed laten wegvallen.** yarl leest de
   host en de poort pas wanneer iemand ze opvraagt. Bij `:abc`, `:99999` of `:443:443` kwam
   daardoor een `ValueError` uit `parse_post`, en verdween het hele bericht uit de sensoren, het
   event en de leesadministratie. Bij `[::1]@` ontstond een `IndexError` die de hele ophaalronde
   liet mislukken. Nu leest `media.py` alle delen binnen één foutafhandeling: zo'n adres wordt
   geweigerd (`url=""`) en het bericht blijft staan. Ook een redirect met zo'n doel is
   `MediaNotAllowed`. Elke andere fout tijdens het opvragen is `MediaUnavailable`, met alleen de
   naam van de fout, en zonder waarschuwing "unexpected" in het log.
3. **Een PNG met een doorzichtige kleur werd een JPEG met die kleur zichtbaar.** Een RGB- of
   grijs-PNG met een tRNS-blok heeft de doorzichtige kleur in `info["transparency"]`. Alleen bij
   palet-PNG's werd daar rekening mee gehouden, zodat er een magenta of zwarte achtergrond
   verscheen. Nu blijft zo'n PNG een PNG met echte doorzichtigheid. Een 16-bit grijze PNG met
   zo'n sleutel gaat ongewijzigd door, omdat de sleutel het omzetten naar 8 bits niet overleeft.
4. **Een adres dat het bericht bleef geven, kostte elke keer een detailverzoek.** Weigert de
   opslag een adres, en geeft het opnieuw opgehaalde bericht datzelfde adres terug, dan deed
   elke foto bij elke paginaweergave een GET, een `GET communityposts/{id}` en dezelfde GET
   nog eens. Drie weergaven van drie foto's kostten zo negen detailverzoeken. Nu volgt bij
   hetzelfde adres meteen `MediaExpired`, en het opnieuw opgehaalde bericht geldt 60 seconden
   voor alle foto's van dat bericht. De test met drie weergaven van twee foto's telt nu één
   detailverzoek en zes GET's.

De reviewer vond geen manier om een geweigerd adres toch op te vragen. aiohttp verbindt met de
host van precies het gecontroleerde adres, ook bij redirects, en IDN-, punt- en poortvarianten
worden goed gelezen. Ook lekte het adres nergens, en de gelijktijdigheid en het annuleren werkten
correct. Wel noemde hij een grens van de regels zelf: die kijken alleen naar de naam. Een
openbare naam die naar een privé-adres wijst, wordt dus niet geweigerd. Het effect blijft beperkt
tot een TLS-handdruk op poort 443, die een interne dienst voor die naam niet kan afronden. Dat
staat nu in DESIGN §19.

## 8. Uitkomst van de live probe (28 november 2026)

Martijn draaide `--media-vorm` op de NUC, met de branch van deze pull request. De regels voor
de foto's:

```text
Media-vorm: 4 van 20 berichten met media, 14 media-items
Velden van het eerste media-item (media[0]): fileName (str), fullPath (str), id (int), order (int), originalPath (null), printPath (null), status (int), thumb_md (str), thumb_sm (str), type (int)
Schema en host van fullPath: https, media.socialschools.eu
Queryparameters (alleen namen): Expires, Hash-Algorithm, Key-Pair-Id, Signature, response-content-disposition
Nog geldig (minuten): 91 (volgens expires)
Toegestaan door de regels van de integratie: ja
GET zonder Authorization en cookies: status 200, Content-Type image/jpeg, 156565 bytes, type volgens de eerste bytes: jpeg
Ander fullPath in het detail (communityposts/{id}): nee
```

Wat dat betekent:

- **Het adres mag.** `fullPath` is een ondertekend CloudFront-adres (`Expires`, `Key-Pair-Id`,
  `Signature`, `Hash-Algorithm`) op `media.socialschools.eu`, een host van Social Schools zelf.
  De regels van de integratie staan het toe.
- **Ophalen werkt zonder token en zonder cookies.** Het antwoord is 200 met een echte JPEG van
  ongeveer 150 KB, ruim binnen de grenzen. De probe gebruikt dezelfde verzendfunctie als de
  integratie en stuurt het adres byte voor byte door, inclusief de gecodeerde
  `response-content-disposition`. De handtekening klopte, wat de keuze voor dat doorsturen
  bevestigt: opnieuw coderen had haar kunnen breken.
- **Geldigheid: ongeveer 90 minuten.** De feed wordt elke 15 minuten opgehaald, dus de adressen
  uit de feed zijn altijd geldig en kosten geen extra verzoek. Alleen een geopend bericht dat
  niet meer in de feed staat, kan na anderhalf uur een verlopen adres hebben. Dan haalt de
  integratie het detail één keer opnieuw op.
- **Het detail geeft hetzelfde adres als de feed.** Social Schools ondertekent dus per
  tijdvak, niet bij elk verzoek. Na het verlopen hoort een nieuw detailverzoek een nieuw adres
  te geven. Geeft het toch hetzelfde adres, dan stopt de integratie meteen met 502, zonder het
  nog eens op te vragen (bevinding 4 van de review). Omdat de cache naar naam en pad kijkt en
  niet naar de handtekening, blijven verkleinde foto's geldig als de handtekening verandert.
- **Geen bestandsnaam naar de browser.** Met `response-content-disposition` stuurt de opslag
  een bestandsnaam mee in `Content-Disposition`. De view stuurt geen headers van de opslag door,
  dus die naam bereikt de browser niet.
- **Niet gebruikt.** `thumb_sm`, `thumb_md`, `type` en `order` heeft de integratie niet nodig;
  bij foto's van deze grootte levert een kleinere bron niets op.

Er hoeft niets aan de code te veranderen.
