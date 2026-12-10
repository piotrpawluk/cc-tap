# cc-tap v3 - oszczędna komunikacja między modelami

Status: propozycja do akceptacji. Kopia do czytania: https://claude.ai/artifact/4QFNMJj2ioj547fAvqcHVC (synchronizowana po każdej zmianie tego pliku). Opisuje zmiany względem [spec-v2.md](spec-v2.md), która pozostaje opisem tego, co działa na `main`. Praca toczy się na osobnej gałęzi; `main` zmienia się dopiero po testach przez mostek.

## Cel

Po obu stronach rozmowy stoi model, nie człowiek. v3 ma zmniejszyć liczbę tokenów i czas w trzech miejscach:

1. kontekst orkiestratora: opisy narzędzi i wyniki wywołań,
2. kontekst sesji roboczych: to, co ładują na starcie, jak myślą i jak odpowiadają,
3. ponowne czytanie kontekstu sesji po wygaśnięciu cache promptu.

Zasady bezpieczeństwa z v2 zostają bez zmian: produkcję i merge robi tylko Peter, cc-tap nie zatwierdza zgód, każda decyzja hooka trafia do audytu.

Punkt wyjścia (pomiar na `main`): opisy 15 narzędzi mają ok. 14,7 tys. znaków, z czego ok. 19% to trzy narzędzia diagnostyczne. Zwarty zapis JSON, już wdrożony, skrócił listę sesji o ok. 20%.

## Część A: zmiany w cc-tap

### A1. Uchwyty zamiast `sid`

- Każda sesja dostaje krótki, stały uchwyt, np. `s7`, zapisany w `~/.cc-tap/handles.json`. Uchwyty nie są używane ponownie.
- Parametr `sid` każdego narzędzia przyjmuje: uchwyt, klucz Jiry (`PC-1001`) albo pełny identyfikator.
- Klucz Jiry działa, gdy wskazuje dokładnie jedną sesję niezarchiwizowaną. W przeciwnym razie narzędzie zwraca błąd `ambiguous` z listą uchwytów.
- Wyniki podają uchwyt w polu `id`. Pełny `sid` zwraca tylko `get_session`.

### A2. Kontrakt odpowiedzi sesji

Sesja robocza kończy każdą turę jedną linią raportu jako ostatnią linią odpowiedzi:

```
R: STAN | klucz=wartość | klucz=wartość | jedno zdanie
R: done | mr=https://gitlab.example.com/g/p/-/merge_requests/12 | pipeline=passed | next=merge by Peter | Fix is on the branch, tests pass.
```

Pola rozdziela ` | `. Pierwsze pole to stan, ostatnie to zdanie, a pola między nimi mają postać `klucz=wartość`.

| Stan | Znaczenie |
| --- | --- |
| `done` | zadanie z wiadomości wykonane |
| `partial` | część wykonana; zdanie mówi, co zostało |
| `blocked` | sesja nie może iść dalej bez orkiestratora |
| `need_peter` | potrzebna decyzja lub działanie Petera |
| `failed` | próba zakończona niepowodzeniem |

Klucze są opcjonalne i krótkie: `mr`, `branch`, `pipeline`, `qa`, `stg`, `file` (ścieżka pliku z dłuższym wynikiem), `next`. Dłuższe treści (specyfikacja, analiza, log) sesja zapisuje do pliku w swoim katalogu scratch i podaje ścieżkę w `file`.

Po stronie cc-tap:

- wynik tury (`send_message` z `wait`, `wait_any`, `tick`) ma pole `report` z rozłożoną linią: `{state, mr, ..., text}`;
- pole `response` z pełnym tekstem jest pomijane, gdy raport istnieje. Parametr `detail: "full"` je przywraca; `read_session` działa bez zmian;
- gdy sesja nie podała raportu, wynik nie ma pola `report`, a `response` jest ucięte do 600 znaków i oznaczone `response_cut: true`. Nie jest to błąd;
- `meta.mr_url` jest uzupełniane z raportu, jeśli orkiestrator nie ustawił go sam.

Kontrakt wymusza styl odpowiedzi z części B. cc-tap nie zmusza sesji do poprawiania tury bez raportu: kosztowałoby to dodatkową turę.

### A3. `tick`: jedno wywołanie na przebudzenie

`tick(since="")` zwraca to, co zmieniło się od poprzedniego wywołania:

```json
{"cursor":"t42","done":[{"id":"s7","jira":"PC-1001","report":{...}}],
 "waiting":[{"id":"s3","kind":"permission","text":"glab ci trigger ..."}],
 "errors":[],"running":["s2","s5"],"cold":["s4"]}
```

- `done`: sesje, które skończyły turę; `waiting`: czekające na Petera; `errors`: tury zakończone błędem lub blokadą hooka; `running`: tylko uchwyty; `cold`: sesje bezczynne dłużej niż czas życia cache.
- Puste listy są pomijane. Gdy nic się nie zmieniło, wynik to `{"cursor":"t42"}`.
- cc-tap pamięta ostatni kursor w `~/.cc-tap/tick.json`. `since` pozwala powtórzyć odczyt od wcześniejszego kursora.
- Pierwsze wywołanie nie ma z czym porównać: zwraca `first: true` oraz tylko `waiting`, `errors`, `running` i `cold`. `running` i `cold` pojawiają się potem tylko wtedy, gdy ich skład się zmienił.
- Treść `report` w `done` pochodzi z pliku zapisanego przez hook `Stop` (A8); gdy go nie ma, z podglądu ostatniej wiadomości. Sesja bez linii raportu dostaje `preview` (ostatnie 300 znaków).
- cc-tap trzyma 20 ostatnich kursorów. Gdy sesja skończyła kilka tur od wskazanego kursora, `done` podaje tylko ostatnią.
- Kursor bez `since` jest wspólny dla wszystkich rozmów korzystających z cc-tap. Druga rozmowa (np. testowa) zaczyna od `tick(since="now")` i dalej podaje własny kursor: wywołanie z `since` nie przesuwa wspólnego kursora, więc główny orkiestrator nie traci tur, które przeczytała inna rozmowa.
- `board` zostaje do pełnego przeglądu na żądanie Petera.

### A4. Odchudzenie wyników

Dotyczy wszystkich narzędzi poza diagnostycznymi:

- pola o wartości `null`, pustej albo domyślnej są pomijane (`origin: local`, `permission_mode: default`, `worker_alive` zgodne ze statusem);
- ścieżki pod katalogiem domowym zaczynają się od `~`; `worktree` i `cwd` są podawane względem `repo`, gdy leżą pod nim;
- czasy są zapisywane jako `2026-12-04T07:02Z`, bez sekund;
- listy obiektów o tych samych polach (`list_sessions`, `board`) mają postać `{"cols":[...],"rows":[[...],...]}`;
- `tools_used` zostaje listą nazw bez powtórzeń: jest już krótka;
- `others` w `wait_any` podaje stan pozostałych sesji jak w v2, pod uchwytami;
- parametr `fields` w `list_sessions` i `get_session` wybiera pola; lista sesji domyślnie ma kolumny `id`, `status`, `jira`, `stage`, `title`, `repo`, `branch`, `last`, `pending`, a kolumna pusta we wszystkich wierszach jest pomijana;
- `compact_results: false` w konfiguracji przywraca pełne obiekty z v2.

### A5. Mniej narzędzi, krótsze opisy

- `list_sessions_raw`, `get_session_events` i `probe_events` są rejestrowane tylko przy `debug_tools: true` w konfiguracji.
- `close_sessions` znika: `close_session` przyjmuje jeden identyfikator albo listę.
- `wait_session` znika: `wait_any` z jednym identyfikatorem robi to samo.
- Opisy pozostałych narzędzi: jedno zdanie i po jednej linii na parametr. Zasady użycia przechodzą do narzędzia `guide`, wywoływanego raz na rozmowę (narzędzie, a nie zasób MCP, bo nie wiadomo, czy mostek przekazuje zasoby).
- Wynik: 11 narzędzi i 7,8 tys. znaków opisów zamiast 15 narzędzi i 14,7 tys.

### A6. Dwa pokrętła: model i wysiłek na zadanie

`start_session` dostaje dwa niezależne parametry:

| Parametr | Wartości | Domyślnie |
| --- | --- | --- |
| `model` | `haiku`, `sonnet`, `opus`, `fable` | `opus` |
| `effort` | `low`, `medium`, `high`, `xhigh` | `medium` |

Lista dozwolonych wartości i wartości domyślne są w konfiguracji (`models`, `efforts`, `default_model`, `default_effort`). Wartość spoza listy daje `invalid_argument`.

Wskazówki dla orkiestratora, w narzędziu `guide`:

| Zadanie | Model | Wysiłek |
| --- | --- | --- |
| odczyty, statusy, wdrożenie QA | `haiku` | `low` |
| poprawki po review, drobne zmiany według gotowej specyfikacji | `sonnet` | `medium` |
| implementacja, testy, MR | `opus` | `medium` |
| specyfikacja, analiza, trudne błędy | `fable` | `high` |

- cc-tap dodaje do polecenia startu `--model` i `--effort`.
- Model i wysiłek ustawia się tylko przy starcie. Polecenia `/model` i `/effort` wysłane przez API sesji nie wykonują się (sprawdzenie 3), więc zmiana w trakcie wymaga nowej sesji: `handoff_session` z A7.
- Model subagentów ustawia `CLAUDE_CODE_SUBAGENT_MODEL` w ustawieniach sesji (domyślnie `haiku`).
- Model i wysiłek są widoczne w obiekcie sesji i w audycie.

### A7. Cache i przekazanie pracy nowej sesji

Po przerwie dłuższej niż czas życia cache (domyślnie 1 h na planie Petera, `cache_ttl_s` w konfiguracji) następna wiadomość czyta cały kontekst sesji od nowa. Wbudowane polecenia `/compact` i `/clear` nie wykonują się, gdy przychodzą przez API sesji (sprawdzenia 3 i 4), więc kontekstu działającej sesji nie da się zmniejszyć na żądanie. Zostają trzy środki:

- Obiekt sesji dostaje `ctx` (zajęty kontekst w tys. tokenów) i `ctx_pct` (procent okna), oba z `external_metadata.context_usage` w API (`used_tokens`, `max_tokens`; okno bywa różne przy tym samym modelu), oraz `cold: true`, gdy od ostatniej aktywności minęło więcej niż `cache_ttl_s`.
- `send_message` do sesji zimnej z `ctx` powyżej `cold_ctx_warn_k` (domyślnie 60) wysyła wiadomość i dodaje w wyniku `note` z kosztem. Nie odmawia.
- `handoff_session(sid, prompt, model, effort, note)` zastępuje sesję nową w tym samym katalogu: z `note: true` najpierw prosi starą o notatkę przekazania w pliku scratch (makro `handoff`), potem ją zamyka i startuje nową z tą notatką i nowym zadaniem. Z `note: false` pomija pierwszy krok, gdy kontekst dla następcy ma już orkiestrator. To jedyna droga do zmiany modelu lub wysiłku i do wyczyszczenia kontekstu.
- Sesje robocze kompaktują kontekst automatycznie po przekroczeniu 200 tys. tokenów (`CLAUDE_CODE_AUTO_COMPACT_WINDOW`, klucz `worker_compact_window`; `0` zostawia domyślne zachowanie Claude Code). Pomiar z 4 grudnia: sześć otwartych sesji roboczych miało od 225 do 364 tys. tokenów. Niższy próg ogranicza koszt każdej wiadomości i każdego zimnego odczytu, kosztem wcześniejszej utraty szczegółów w długich zadaniach.

Reguła dla orkiestratora: po `done` kończącym zgłoszenie wybiera `handoff_session` bez notatki (ten sam komponent, następne zgłoszenie) albo `close_session`. Sesji nie zostawia się bezczynnej z dużym kontekstem.

### A8. Hook `Stop` jako sygnał końca tury

Sprawdzone w sesji w tle (sprawdzenie 6): hook odpala się po każdej turze i dostaje `last_assistant_message` równe odpowiedzi, `session_id` równe identyfikatorowi transkryptu, `prompt_id` osobne dla każdej tury, `background_tasks` i `effort`.

- Hook `Stop` (ten sam program `cc_tap_guard`) zapisuje do `~/.cc-tap/turns/<identyfikator transkryptu>.json`: czas, `prompt_id`, `last_assistant_message` (po maskowaniu sekretów) i listę zadań w tle.
- Hook `Notification` z dopasowaniem `permission_prompt` zapisuje tam znacznik oczekiwania na zgodę.
- `tick` bierze z tych plików odpowiedź kończącą turę i znacznik tury. `wait_any` nadal czyta zdarzenia z API (potrzebuje z nich narzędzi i blokad); przejście na pliki jest odłożone do czasu, gdy pomiar pokaże, że warto.
- Hook niczego nie blokuje i nie wypisuje nic do sesji. Jego błąd nie wpływa na sesję.
- Tura zakończona wywołaniem narzędzia nie odpala hooka `Stop`, więc brak pliku nie znaczy, że tura trwa: po `stop_hook_grace_s` (domyślnie 20 s) bez nowych zdarzeń cc-tap sprawdza sesję w API.

Efekt: koniec tury jest widoczny od razu, bez stronicowania zdarzeń; mniej zapytań do API.

### A9. Angielski między modelami

- Narzędzie `guide` i styl odpowiedzi ustalają: wiadomości orkiestrator-sesja i raporty są po angielsku.
- Język artefaktów się nie zmienia: commity, opisy MR, komentarze w Jirze i specyfikacje zostają w języku projektu.
- Orkiestrator pisze do Petera po polsku.

### Nowe kody błędów

| Kod | Kiedy |
| --- | --- |
| `ambiguous` | klucz Jiry wskazuje więcej niż jedną sesję |

## Część B: konfiguracja Claude Code dla sesji roboczych

### B1. Jedno polecenie konfiguruje wszystko

`cc_tap setup` zapisuje do `~/.cc-tap/worker/` komplet plików i wypisuje, co zmienił. `start_session` uruchamia to samo, gdy pliki pochodzą ze starszej wersji cc-tap, więc ręczne `--print-settings` po aktualizacji przestaje być potrzebne.

| Plik | Zawartość |
| --- | --- |
| `settings.json` | reguły i hooki z v2 oraz ustawienia z B2 |
| `plugin/` | wtyczka `cc-tap-worker`: styl odpowiedzi i makra |
| `mcp.json` | serwery MCP dostępne dla sesji roboczych; domyślnie żadne |

Polecenie startu sesji:

```
claude --bg --name T --remote-control T --permission-mode M \
  --model <model> --effort <wysiłek> \
  --settings ~/.cc-tap/worker/settings.json \
  --plugin-dir ~/.cc-tap/worker/plugin \
  --strict-mcp-config --mcp-config ~/.cc-tap/worker/mcp.json -- "<prompt>"
```

Po starcie cc-tap czyta zdarzenie `init` sesji, które podaje `model`, `effort` i `permissionMode`, i porównuje je z tym, o co prosił. Rozbieżność trafia do wyniku `start_session` jako `not_applied` i do audytu. Pole `output_style` niczego nie dowodzi: powtarza wpisaną nazwę także wtedy, gdy styl nie został zastosowany.

### B2. Ustawienia sesji

| Klucz | Wartość | Po co |
| --- | --- | --- |
| `outputStyle` | `cc-tap-worker:worker` | kontrakt odpowiedzi (B3); styl z wtyczki działa tylko pod nazwą z przedrostkiem wtyczki |
| `autoMemoryEnabled` | `false` | pamięć trzyma orkiestrator i Jira |
| `promptSuggestionEnabled` | `false` | podpowiedzi czyta tylko człowiek |
| `awaySummaryEnabled` | `false` | jak wyżej |
| `env.CLAUDE_CODE_SUBAGENT_MODEL` | `haiku` | tańsze subagenty |
| `claudeMdExcludes` | lista z `worker_memory_excludes` w konfiguracji (domyślnie pusta) | pliki pamięci (`CLAUDE.md`, reguły), których sesje robocze nie ładują; potwierdzone przez mostek 4 grudnia: z pięcioma wykluczeniami kontekst startowy spadł ze 110 do 81 tys. tokenów |
| `env.CLAUDE_CODE_AUTO_COMPACT_WINDOW` | `worker_compact_window` z konfiguracji (domyślnie 200000) | niższy próg automatycznej kompakcji (A7) |
| `hooks.Stop`, `hooks.Notification` | `cc_tap_guard` | sygnał końca tury (A8) |

`CLAUDE.md` projektu jest ładowany jak dotąd: sesja potrzebuje zasad repozytorium. Czasu życia cache nie ustawiamy; na planie Petera domyślnie wynosi 1 h. Limit wyjścia poleceń (`BASH_MAX_OUTPUT_LENGTH`) zostaje domyślny.

### B3. Styl odpowiedzi `cc-tap-worker`

Plik stylu we wtyczce, z `keep-coding-instructions: true`. Treść, w skrócie:

- czytelnikiem jest inny model; bez wstępów, podsumowań, pytań grzecznościowych i formatowania dla człowieka;
- w trakcie pracy nie opisuj kroków; pisz tylko to, czego odbiorca potrzebuje do decyzji;
- dłuższy wynik zapisz do pliku w katalogu scratch i podaj ścieżkę;
- ostatnia linia każdej tury to raport `R:` według A2;
- wiadomości od orkiestratora są po angielsku i tak odpowiadaj; artefakty pisz w języku projektu;
- pytania o zgodę i decyzje Petera działają jak dotąd: styl niczego w nich nie zmienia.

### B4. Makra

Standardowe procedury są umiejętnościami (skills) we wtyczce. Orkiestrator wysyła nazwę i argumenty, a pełna instrukcja ładuje się dopiero w sesji roboczej i nie zajmuje kontekstu orkiestratora.

Lista wynika z przeglądu poleceń, które orkiestrator wysłał sesjom od 2 do 4 grudnia:

| Makro | Argumenty | Co robi | Oparte na |
| --- | --- | --- | --- |
| `spec` | klucz Jiry; opcjonalnie `publish=mr` | analiza zgłoszenia, specyfikacja i plan w pliku scratch albo jako MR z samą dokumentacją | 6 poleceń |
| `implement` | klucz Jiry; ścieżka specyfikacji albo decyzje Petera | gałąź we własnym worktree, zmiana, testy, MR, pipeline, pierwsze review Duo | 7 poleceń; MR był zawsze częścią implementacji |
| `mr` | adres MR | odświeżenie istniejącego MR: konflikt z gałęzią główną, opis, ponowny pipeline | 1 polecenie |
| `review-fix` | adresy MR | czyta wątki review, poprawia to, co należy do MR, odpowiada w każdym wątku | 7 poleceń |
| `qa` | numery MR albo klucze Jiry; opcjonalnie `verify` | tag snapshot, build, `qa_aoa_deploy`, test na QA, komentarz w Jirze; `verify` powtarza testy bez wdrożenia | 13 poleceń |
| `jira` | klucze i żądana zmiana | porządki w Jirze: statusy z komentarzem, sprint, zgłoszenia następcze | 4 polecenia |
| `status` | zakres | przegląd tylko do odczytu, np. wersje komponentów na środowiskach; wynik jako tabela w pliku | 2 polecenia |
| `handoff` | - | notatka przekazania do pliku scratch: stan zgłoszeń, MR, ostatni tag i obraz na QA, co przetestowano, decyzje Petera, obowiązujące zasady | brak przykładów; dotąd kontekst pisał orkiestrator w prompcie startowym |

Poza makrami zostają: przekazywanie decyzji Petera do działającej sesji (zwykła wiadomość; najczęstszy typ po promptach startowych), cykliczny przegląd logów produkcji, jednorazowe zadania operacyjne, pisma do innych zespołów, dzielenie i zamykanie MR.

**Zasady stałe raz na sesję.** W dotychczasowych poleceniach te same zasady wracały w niemal każdej wiadomości: merge i produkcja tylko Peter, staging tylko na wyraźne polecenie, cudze worktree nietykalne, pliki tymczasowe w scratch, kiedy wolno zmieniać Jirę. v3 trzyma je w jednym pliku `~/.cc-tap/rules.md`, który `cc_tap setup` dołącza do stylu odpowiedzi. Sesja czyta je raz na starcie, makra i wiadomości ich nie powtarzają, a zmiana zasady to edycja jednego pliku.

**Treść makr i zasad nie trafia do repozytorium.** Repozytorium cc-tap jest publiczne, a procedury zawierają nazwy hostów, ścieżki projektów i nazwy kont testowych. Makra leżą w `~/.cc-tap/macros/` (plik `<nazwa>.md` albo `<nazwa>/SKILL.md`), zasady w `~/.cc-tap/rules.md`; `cc_tap setup` buduje z nich wtyczkę w `~/.cc-tap/worker/`. Makro wywołane wiadomością `/cc-tap-worker:<nazwa>` uruchamia model sesji przez narzędzie `Skill` (sprawdzenie 5), więc jest zwykłą turą z zadaniem. Repozytorium zawiera tylko szablony bez danych firmy.

`tagged()` nie dodaje znacznika nadawcy przed wiadomością zaczynającą się od `/`, bo polecenie musi stać na początku (zrobione na gałęzi).

### B5. Notatki środowiskowe

Krótkie sesje nie mają wiedzy, którą długie zbierały po drodze: gdzie leżą dane konta testowego, jak dojść do logów, jak pisać do Jiry. 4 grudnia sesja wdrażająca na QA wróciła z `partial`, bo stanęła na trzech takich rzeczach, a wcześniej tego samego dnia inne sesje odkrywały je od zera.

- Plik `~/.cc-tap/notes/env.md` (klucz `env_notes_file`) jest dołączany do stylu odpowiedzi każdej sesji roboczej, po zasadach stałych. Obejmuje `start_session` i `handoff_session`. Działające sesje zostają przy tym, z czym wystartowały.
- Limit rozmiaru: `env_notes_max_bytes`, domyślnie 8192. Plik ponad limit jest ucinany na końcu linii, a `cc_tap setup` wypisuje ostrzeżenie.
- Notatki zawierają fakty i miejsca, w których leżą sekrety (ścieżka pliku, nazwa zmiennej), nigdy wartości. Wartość wyglądająca na sekret jest maskowana przed dołączeniem, a `cc_tap setup` wypisuje ostrzeżenie.
- Sesja dostaje regułę: wartości sekretów czyta tam, gdzie wskazują notatki, używa i nigdy nie wypisuje; nieaktualny fakt zgłasza w raporcie kluczem `stale=`.
- `note_env(section, text)` ustawia treść jednej sekcji (`## nazwa`): tworzy ją, zastępuje albo, przy pustym tekście, usuwa. Odmawia, gdy wynik przekroczyłby limit albo zawierał wartość wyglądającą na sekret. Każde wywołanie trafia do audytu ze skrótem treści, bez treści.
- Treść notatek, tak jak zasady i makra, nie trafia do repozytorium.

### B6. Jira z sesji roboczej

Sesje robocze nie mają serwerów MCP (decyzja 2), więc konektor Atlassiana nie jest w nich dostępny, a `curl` z tokenem wymagał zgody przy każdym wywołaniu. Jedną drogą dostępną zawsze jest polecenie `cc_tap_jira`, instalowane razem z cc-tap:

- `cc_tap_jira get KEY`: tytuł, status, etykiety i dostępne przejścia;
- `cc_tap_jira comment KEY --file plik` (albo `--text`);
- `cc_tap_jira label KEY --add x --remove y`;
- `cc_tap_jira transition KEY "status albo nazwa przejścia" --field "Nazwa pola=wartość" --file plik-z-komentarzem`.

Polecenie potrafi tylko te cztery rzeczy. Poświadczenia bierze ze zmiennych `JIRA_USERNAME` i `JIRA_API_TOKEN`: ze środowiska, a gdy sesja w tle ich nie odziedziczyła, z `~/.zshrc`. Token nie pojawia się w wierszu poleceń ani w transkrypcie. Adres Jiry podaje klucz `jira_base_url` w konfiguracji; dopiero gdy jest ustawiony, ustawienia sesji dostają regułę zezwalającą na `cc_tap_jira` bez pytania. Przejście, które wymaga pól, kończy się błędem z ich listą zamiast zgadywania. Zmiany trafiają do audytu.

Gdy mimo to zapis się nie uda, sesja zapisuje gotowy komentarz w pliku scratch i podaje go w raporcie kluczem `jira=`; orkiestrator publikuje go swoim konektorem.

Pamięć automatyczna pozostaje wyłączona (decyzja 3). Notatki ją zastępują w zakresie wiedzy o środowisku i mają jednego autora, którego wpisy są audytowane.

### B7. Pliki z sekretami i skrypty pomocnicze

Notatki mówią, gdzie leży sekret; ten rozdział określa, jak sesja może go użyć, nie pokazując go.

- **Katalog `~/.cc-tap/secrets/`**: pliki z liniami `NAZWA=wartość`, zakładane przez Petera (`chmod 600`). Sesja używa ich tylko jako `source <plik>` w tym samym poleceniu, które potrzebuje wartości.
- **Guard odmawia** (reguła `secrets-file`) każdego innego polecenia, w którym pojawia się ścieżka katalogu: `cat`, `grep`, `cp`, `ls`, przekierowanie, także wewnątrz `sh -c`. Narzędzia `Read` i `Edit` mają na ten katalog reguły `deny`.
- **Guard odmawia** (reguła `secrets-print`) polecenia, które wczytuje plik sekretów i zarazem wypisuje jego zmienne (`echo $NAZWA`, `printf`, `cat`), całe środowisko (`env`, `printenv`, `set`, `export -p`, `declare`) albo włącza śledzenie (`set -x`, `bash -x`).
- **Maskowanie**: wartości z tych plików są zastępowane znacznikiem w każdym tekście, który cc-tap przekazuje dalej (wyniki narzędzi, raporty z haka `Stop`, audyt). Nie dotyczy to zmiennych o nazwach kończących się na `_USER`, `_USERNAME`, `_LOGIN`, `_URL`, `_HOST` ani wartości krótszych niż 6 znaków.
- **Katalog `~/.cc-tap/bin/`**: skrypty pomocnicze Petera (np. tunel do Grafany, zapytanie do Loki). Sesja uruchamia je bez pytania i może je czytać (`ls`, `cat`, `grep`); każde inne polecenie, które wymienia ten katalog, w tym przekierowanie do niego, guard odrzuca (reguła `helper-scripts`), a `Edit` ma regułę `deny`. Odmowa zamiast pytania, bo w trybie `auto` decyzja `ask` haka nie dociera do Petera.
- **Katalog `~/.cc-tap/run/`**: stan zalogowania zostawiany przez skrypty pomocnicze (np. ciasteczka przeglądarki po `qa-signin`). Sesja podaje ścieżkę pliku programowi, który go używa (argument albo zmienna w tym samym poleceniu); polecenia, które plik pokazują lub kopiują (`cat`, `jq`, `grep`, `cp`, przekierowanie), guard odrzuca (reguła `run-state`), a `Read` i `Edit` mają reguły `deny`. Każdy tekst o długości 16 znaków i więcej z plików JSON w tym katalogu, poza nazwami, domenami, ścieżkami i adresami, jest maskowany tak jak sekrety. Decyzja Petera z 6 grudnia: stan leży poza katalogiem sekretów, bo sesje muszą go używać.
- Treść skryptu zapisywanego przez `cat > plik <<'EOF'` nie jest sprawdzana pod kątem ścieżki sekretów: to tekst pliku, nie polecenia tej linii.

Ograniczenie: guard czyta tekst polecenia, nie śledzi powłoki. Sesja, która najpierw przejdzie do katalogu, a potem odczyta plik ścieżką względną, albo wypisze zmienną w osobnym skrypcie, ominie reguły; wtedy działa już tylko maskowanie po stronie cc-tap, a w transkrypcie na Macu wartość zostaje. Limit notatek podniesiony do 8192 bajtów.

### B8. Konta i sesje bez Remote Control

Peter ma dwa konta Claude: firmowe (DrFirst, Team/Enterprise) i prywatne. Organizacja firmowa ma Remote Control wyłączone polityką, a cc-tap widzi sesje tylko przez Remote Control. Dlatego konto dostaje w konfiguracji sposób prowadzenia sesji:

```json
"accounts": {
  "work":    {"config_dir": "~/.claude-work", "mode": "local"},
  "private": {"mode": "remote"}
},
"default_account": "work"
```

- `mode: "remote"`: jak dotąd, sesja w tle z Remote Control, czytana przez API. Tylko dla domyślnego katalogu konfiguracji.
- `mode: "local"`: sesja prowadzona tura po turze przez `claude -p`. Pierwsza wiadomość startuje rozmowę z identyfikatorem nadanym przez cc-tap (`--session-id`), każda następna ją wznawia (`--resume`). Proces dostaje `CLAUDE_CONFIG_DIR` konta, te same ustawienia, styl, makra, model i wysiłek co sesje Remote Control. Między turami nie działa żaden proces.
- `start_session(account=...)` wybiera konto; bez parametru obowiązuje `default_account`. Bez klucza `accounts` wszystko działa jak przed tą zmianą.
- Identyfikator sesji lokalnej ma postać `local_<uuid>`; uchwyty (`s7`), klucze Jiry, `tick`, `board`, `get_session`, `read_session`, `send_message`, `wait_any`, `interrupt_session`, `close_session`, `set_meta` i `handoff_session` działają na obu rodzajach. Tablica ma kolumnę `account`.
- Stan sesji lokalnej to rekord w `~/.cc-tap/headless/`, wynik JSON każdego procesu i transkrypt rozmowy w katalogu konta. Raport `R:` i znacznik tury pochodzą z haka `Stop`, tak jak dla sesji Remote Control.

Różnice w zachowaniu sesji lokalnych:

- **Brak pytań o zgodę.** Nikt nie jest podłączony, więc wywołanie wymagające zgody jest odrzucane, a tura trwa dalej; wynik tury podaje je w `permission_denied`. Stan „czeka na Petera" nie występuje. O tym, co sesja może, decydują tryb uprawnień, reguły `allow` i guard.
- **Jedna wiadomość naraz.** Wiadomość wysłana w trakcie tury daje błąd `busy`; dwa równoległe wznowienia zepsułyby transkrypt.
- **`wait_any`** przyjmuje w jednym wywołaniu sesje jednego rodzaju; `tick` pokazuje wszystkie.
- **Przerwanie** to sygnał `SIGINT` do grupy procesu; rozmowę można potem wznowić kolejną wiadomością.
- **Limit użycia** kończy turę błędem. cc-tap rozpoznaje go po treści błędu i oznacza wynik oraz wpis w `tick` polem `limit: true`. Dokumentacja nie opisuje tekstu ani kodu wyjścia w tym trybie, więc rozpoznawanie jest do potwierdzenia przy pierwszym prawdziwym limicie.
- **Rozmiar kontekstu (`ctx`)** nie jest dla tych sesji podawany.

Zmiana konta: `handoff_session(sid, prompt, account=...)` zamyka sesję i startuje nową na wskazanym koncie; bez parametru konto zostaje to samo. Orkiestrator zmienia konto tylko na polecenie Petera (decyzja z 10 grudnia: konto prywatne jest dopuszczone do pracy nad kodem DrFirst, a przełączenie nie dzieje się samo). Sesja zatrzymana na limicie nie napisze notatki przekazania, więc w tym przypadku `note=false`, a kontekst idzie w prompcie.

Sprawdzone na Macu 10 grudnia: `claude -p` na koncie firmowym startuje i wznawia rozmowę, ładuje ustawienia sesji roboczej i uruchamia makro `/cc-tap-worker:status`. `claude remote-control` na tym koncie kończy się komunikatem o wyłączeniu przez politykę organizacji.

## Sprawdzenia przez mostek

Wykonane 4 grudnia na Claude Code 2.1.336.

| Nr | Pytanie | Wynik | Skutek |
| --- | --- | --- | --- |
| 1 | czy `claude --bg` przyjmuje razem `--model`, `--effort`, `--plugin-dir`, `--strict-mcp-config` i `--remote-control` | tak; model i wysiłek widać w zdarzeniu `init`, wtyczka ładuje styl i makra | polecenie startu jak w B1; tytuł sesji ustawia `--name` |
| 2 | czy `outputStyle` z pliku `--settings` działa, a styl może pochodzić z wtyczki | tak, pod nazwą `<wtyczka>:<styl>`; sama nazwa stylu jest przyjmowana bez błędu i nie działa | `outputStyle: cc-tap-worker:worker` |
| 3 | czy `/compact`, `/clear`, `/model`, `/effort` wysłane przez API sesji wykonują się jako polecenia | nie; trafiają do modelu jako zwykły tekst i kosztują turę | bez `tune_session`, `compact_session` i `reuse_session`; A6 tylko przy starcie, A7 przez `handoff_session` |
| 4 | czy po `/clear` sesja zachowuje ten sam identyfikator | nie dotyczy: `/clear` się nie wykonuje | jak wyżej |
| 5 | czy makro z wtyczki uruchamia się z wiadomości przez Remote Control | tak; `/cc-tap-probe:ping abc` zwróciło oczekiwaną odpowiedź przez narzędzie `Skill` | B4 bez zmian |
| 6 | czy hook `Stop` w sesji w tle dostaje `last_assistant_message` | tak, po każdej turze | A8 bez zmian |
| 7 | czy API sesji podaje rozmiar kontekstu | tak, w `external_metadata.context_usage`; `usage` jest puste dla sesji lokalnych | `ctx` z API |

Dodatkowo: krótki identyfikator sesji w tle to pierwsze 8 znaków identyfikatora transkryptu, a `claude stop` przyjmuje tylko krótki. `close_session` na `main` już z tego korzysta.

## Kolejność prac

1. Sprawdzenia przez mostek. Zrobione.
2. A5, A1, A4: kształt wyników i narzędzi. Zrobione na gałęzi, do sprawdzenia przez mostek.
3. B1-B3 i A2: `cc_tap setup`, styl odpowiedzi, zasady stałe, raport `R:`. Zrobione na gałęzi, do sprawdzenia przez mostek.
4. A6: `model` i `effort` w `start_session`, porównanie ze zdarzeniem `init` (`not_applied`). Zrobione na gałęzi.
5. A8 i A3: hooki `Stop` i `Notification`, `tick`. Zrobione na gałęzi, do sprawdzenia przez mostek.
6. A7 i B4: `ctx`, `cold`, `handoff_session`, wgranie makr. Zrobione na gałęzi (makra sprawdzone przez mostek: uruchamiają się przez narzędzie `Skill`); `handoff_session` do sprawdzenia przez mostek.
7. Aktualizacja `spec-v2.md` do stanu po scaleniu i synchronizacja kopii w Claude Docs. Zrobione; gałąź scalona do `main` 4 grudnia.

Po każdym kroku test przez mostek na gałęzi.

## Pomiar

Przed krokiem 2 i po kroku 6 ten sam scenariusz: start sesji, jedno zadanie do MR, trzy odpytania stanu, zamknięcie. Mierzone: znaki opisów narzędzi, łączna liczba znaków wyników cc-tap, tokeny sesji roboczej z `usage`. Cel: wyniki cc-tap o połowę krótsze.

## Decyzje

| Nr | Decyzja | Ustalenie |
| --- | --- | --- |
| 1 | model i wysiłek | dwa osobne parametry; domyślnie `opus` i `medium` (Peter, 4 grudnia) |
| 2 | serwery MCP potrzebne sesjom roboczym | żadne; Jira i GitLab przez CLI. Na próbę, do korekty |
| 3 | pamięć automatyczna w sesjach roboczych | wyłączona. Na próbę, do korekty |
| 4 | lista i treść makr | lista z B4, spisana przez orkiestratora Petera z historii poleceń; tworzenie MR wchodzi do `implement`, doszły `jira` i `status` |
| 7 | gdzie leży treść makr i zasad stałych | poza repozytorium, w `~/.cc-tap/` (repozytorium jest publiczne) |
| 8 | niższy próg automatycznej kompakcji w sesjach roboczych | tak, 200 tys. tokenów (Peter, 4 grudnia) |
| 5 | usunięcie `wait_session` i `close_sessions` | tak |
| 6 | zakres angielskiego | tylko wiadomości orkiestrator-sesja i raporty; artefakty w języku projektu |
