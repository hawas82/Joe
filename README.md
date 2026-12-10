# Joe — Automatyczne powiadomienia TV EPG (epg.ovh → E-mail + Kalendarz `.ics`)

Skrypt w czystym Pythonie (bez zewnętrznych zależności) oraz workflow **GitHub Actions**, który codziennie sprawdza polską ramówkę TV z [`https://epg.ovh/pltv.gz`](https://epg.ovh/) (~796 kanałów, ~5 dni do przodu) i wysyła powiadomienie e-mail, gdy pojawi się film **„Czekając na Joe”** (*Touching the Void*, 2003) lub inny tytuł z listy [`watchlist.json`](watchlist.json).

## Jak to działa

1. **Codzienny harmonogram (`17:17 UTC` = `18:17 CET` / `19:17 CEST`)**:
   Workflow [`.github/workflows/check-epg.yml`](.github/workflows/check-epg.yml) pobiera `https://epg.ovh/pltv.gz` (ok. 2 godziny po codziennej aktualizacji pliku na `epg.ovh`) i strumieniowo przeszukuje XML.
2. **Inteligentne dopasowanie**:
   - ignoruje wielkość liter oraz polskie znaki (w tym `ł`/`Ł`),
   - sprawdza wszystkie tagi `<title>` (polski i angielski), `<sub-title>` oraz słowa kluczowe w `<desc>` (`Siula Grande`, `Joe Simpson`),
   - filtruje rok produkcji (`[2003, 2004]`, gdy rok jest podany w EPG), aby uniknąć fałszywych trafień.
3. **Brak duplikatów**:
   Wysłane emisje są zapisywane w [`state/notified.json`](state/notified.json) (bez żadnych adresów e-mail ani danych osobowych). Jeśli ta sama emisja wisi w EPG przez 5 dni lub przesunie się o kilka minut (±15 min), nie dostaniesz powtórnego maila. Powtórki o innej godzinie lub na innym kanale wywołają nowy alert.
4. **E-mail + plik `.ics`**:
   Wszystkie nowo znalezione emisje trafiają w **jednej zbiorczej wiadomości** (tekst + HTML) z załącznikiem **`emisje-tv.ics`** i przypomnieniem 30 minut przed seansem — jednym kliknięciem dodasz emisję do Kalendarza Google / Apple / Outlooka.
5. **Cotygodniowy raport statusowy (heartbeat co 7 dni)**:
   Nawet jeśli przez 7 dni nie pojawi się żadne nowe trafienie, skrypt wyśle krótki e-mail statusowy potwierdzający, że monitor nadal działa poprawnie (ze statystykami z `epg.ovh`, bez załącznika `.ics`). Wysłanie alertu o nowej emisji resetuje 7-dniowy licznik. Interwał możesz zmienić w [`watchlist.json`](watchlist.json) przez pole `"heartbeat_days"` (lub ustawić `0`, aby wyłączyć raporty).
6. **Bezpieczeństwo transakcyjne i ochrona przed wyłączeniem crona**:
   Plik `state/notified.json` jest aktualizowany dopiero **po** udanej wysyłce SMTP. Dodatkowo w publicznych repozytoriach GitHub wyłącza harmonogram po 60 dniach braku commitów — krok *keepalive* automatycznie odświeża aktywność workflow bez zaśmiecania historii pustymi commitami.

---

## Konfiguracja (wymagane sekrety GitHub)

Wejdź w swoim repozytorium na GitHubie w:  
**Settings → Secrets and variables → Actions → New repository secret**

### Najprostsza konfiguracja (Gmail — wystarczą 2 sekrety)

W Gmailu nie używa się zwykłego hasła do konta, tylko **Hasła do aplikacji (App Password)**:
1. Włącz weryfikację dwuetapową (2FA) na koncie Google (jeśli jeszcze nie jest aktywna).
2. Wejdź na [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords), utwórz hasło np. o nazwie `GitHub EPG` i skopiuj 16-znakowy kod.
3. Dodaj w GitHub Secrets:

| Nazwa sekretu | Wartość | Wymagany? |
| --- | --- | --- |
| `SMTP_USER` | Twój adres Gmail, np. `twoj.adres@gmail.com` | **Tak** |
| `SMTP_PASSWORD` | 16-znakowe **Hasło do aplikacji** Gmaila | **Tak** |

Domyślnie wiadomość zostanie wysłana na ten sam adres (`SMTP_USER`), przez `smtp.gmail.com:465`.

### Opcjonalne sekrety (inny odbiorca lub inny serwer SMTP)

| Nazwa sekretu | Domyślnie | Opis |
| --- | --- | --- |
| `EMAIL_TO` | wartość `SMTP_USER` | Inny adres odbiorcy lub kilka adresów oddzielonych przecinkiem (np. `ja@example.com, druga@example.com`) |
| `EMAIL_FROM` | `TV Alert (EPG) <SMTP_USER>` | Nagłówek nadawcy |
| `SMTP_HOST` | `smtp.gmail.com` | Adres serwera SMTP |
| `SMTP_PORT` | `465` | Port SMTP (`465` używa `SMTP_SSL`, inne porty np. `587` używają `STARTTLS`) |

Przykładowe ustawienia dla innych dostawców:
- **Outlook / Hotmail / Office 365**: `SMTP_HOST=smtp-mail.outlook.com`, `SMTP_PORT=587`
- **iCloud Mail**: `SMTP_HOST=smtp.mail.me.com`, `SMTP_PORT=587` (+ hasło do aplikacji Apple)
- **WP / Onet / Interia**: `poczta.wp.pl` (`465`), `smtp.poczta.onet.pl` (`465`), `poczta.interia.pl` (`465`)
- **Resend SMTP**: `SMTP_HOST=smtp.resend.com`, `SMTP_PORT=465`, `SMTP_USER=resend`, `SMTP_PASSWORD=re_...`, plus ustawiony `EMAIL_FROM` ze zweryfikowanej domeny.

---

## Jak przetestować od razu po ustawieniu sekretów

1. Przejdź do zakładki **Actions** w repozytorium na GitHubie.
2. Wybierz workflow **Check EPG & Notify**.
3. Kliknij **Run workflow** → zaznacz **`test_email` = `true`** → kliknij **Run workflow**.
4. Po ok. 15–20 sekundach dostaniesz wiadomość `[TEST] Powiadomienia TV EPG (epg.ovh) działają poprawnie` ze statystykami z aktualnej ramówki i przykładowym plikiem `emisje-tv.ics` (stan `state/notified.json` pozostanie nienaruszony).

> **Wskazówka:** Jeśli w ustawieniach sekretów pominiesz `SMTP_USER` lub `SMTP_PASSWORD`, codzienne uruchomienie od razu zakończy się błędem (zamiast cicho przejść i zawieść dopiero za kilka miesięcy, gdy film pojawi się w ramówce).

---

## Dodawanie kolejnych filmów lub programów

Edytuj plik [`watchlist.json`](watchlist.json), dodając kolejny obiekt do tablicy `items`:

```json
{
  "id": "unikalny-identyfikator",
  "name": "Czytelna nazwa filmu",
  "title_patterns": ["polski tytul", "original title"],
  "desc_keywords": ["opcjonalne slowo kluczowe z opisu"],
  "years": [2003],
  "channels": []
}
```

- `channels: []` przeszukuje wszystkie kanały; możesz też wpisać listę konkretnych kanałów, np. `["Film Mania", "TVP Dokument"]`.
- `years: []` wyłącza filtrowanie po roku produkcji.

---

## Testowanie lokalne

Wymagany jest wyłącznie Python 3.12+ (zero zależności zewnętrznych):

```bash
# Testy jednostkowe
python3 -m unittest discover -s tests -v

# Test na żywych danych z epg.ovh bez wysyłania maila i bez zapisu stanu
python3 scripts/check_epg.py --dry-run

# Test wysyłki maila (wymaga ustawionych zmiennych SMTP_USER i SMTP_PASSWORD)
SMTP_USER="twoj@gmail.com" SMTP_PASSWORD="haslo-aplikacji" python3 scripts/check_epg.py --test-email
```
