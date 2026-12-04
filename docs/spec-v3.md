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

- Każda sesja dostaje krótki, stały uchwyt, np. `s7`, zapisany w `meta.json`. Uchwyty nie są używane ponownie.
- Parametr `sid` każdego narzędzia przyjmuje: uchwyt, klucz Jiry (`PC-1001`) albo pełny identyfikator.
- Klucz Jiry działa, gdy wskazuje dokładnie jedną sesję niezarchiwizowaną. W przeciwnym razie narzędzie zwraca błąd `ambiguous` z listą uchwytów.
- Wyniki podają uchwyt w polu `id`. Pełny `sid` zwraca tylko `get_session`.

### A2. Kontrakt odpowiedzi sesji

Sesja robocza kończy każdą turę jedną linią raportu jako ostatnią linią odpowiedzi:

```
R: <stan> | <klucz>=<wartość> | ... | <jedno zdanie>
```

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
- gdy sesja nie podała raportu, wynik ma `report: null` i `response` ucięte do 600 znaków. Nie jest to błąd;
- `meta.stage` i `meta.mr_url` są uzupełniane z raportu, jeśli orkiestrator nie ustawił ich sam.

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
- `board` zostaje do pełnego przeglądu na żądanie Petera.

### A4. Odchudzenie wyników

Dotyczy wszystkich narzędzi poza diagnostycznymi:

- pola o wartości `null`, pustej albo domyślnej są pomijane (`origin: local`, `permission_mode: default`, `worker_alive` zgodne ze statusem);
- ścieżki pod katalogiem domowym zaczynają się od `~`; `worktree` i `cwd` są podawane względem `repo`, gdy leżą pod nim;
- czasy są zapisywane jako `2026-12-04T07:02Z`, bez sekund;
- listy obiektów o tych samych polach (`list_sessions`, `board`) mają postać `{"cols":[...],"rows":[[...],...]}`;
- `tools_used` to licznik na narzędzie (`{"Bash":12,"Edit":3}`), nie lista wywołań;
- `others` w `wait_any` zawiera tylko sesje, których stan zmienił się w czasie czekania;
- parametr `fields` w `list_sessions` i `get_session` wybiera pola.

### A5. Mniej narzędzi, krótsze opisy

- `list_sessions_raw`, `get_session_events` i `probe_events` są rejestrowane tylko przy `debug_tools: true` w konfiguracji.
- `close_sessions` znika: `close_session` przyjmuje jeden identyfikator albo listę.
- `wait_session` znika: `wait_any` z jednym identyfikatorem robi to samo.
- Opisy pozostałych narzędzi: jedno zdanie i po jednej linii na parametr. Zasady użycia przechodzą do zasobu `cc-tap://guide`, czytanego raz na rozmowę.
- Cel: opisy narzędzi poniżej 6 tys. znaków.

### A6. Dwa pokrętła: model i wysiłek na zadanie

`start_session` dostaje dwa niezależne parametry:

| Parametr | Wartości | Domyślnie |
| --- | --- | --- |
| `model` | `haiku`, `sonnet`, `opus`, `fable` | `opus` |
| `effort` | `low`, `medium`, `high`, `xhigh` | `medium` |

Lista dozwolonych wartości i wartości domyślne są w konfiguracji (`models`, `efforts`, `default_model`, `default_effort`). Wartość spoza listy daje `invalid_argument`.

Wskazówki dla orkiestratora, w zasobie `cc-tap://guide`:

| Zadanie | Model | Wysiłek |
| --- | --- | --- |
| odczyty, statusy, wdrożenie QA | `haiku` | `low` |
| poprawki po review, drobne zmiany według gotowej specyfikacji | `sonnet` | `medium` |
| implementacja, testy, MR | `opus` | `medium` |
| specyfikacja, analiza, trudne błędy | `fable` | `high` |

- cc-tap dodaje do polecenia startu `--model` i `--effort`.
- `tune_session(sid, model, effort)` zmienia jedno albo oba pokrętła działającej sesji, wysyłając `/model` i `/effort` przez Remote Control. Działa tylko dla sesji `idle`.
- Model subagentów ustawia `CLAUDE_CODE_SUBAGENT_MODEL` w ustawieniach sesji (domyślnie `haiku`).
- Model i wysiłek są widoczne w obiekcie sesji i w audycie.

Zmiana modelu w trakcie sesji unieważnia jej cache, więc opłaca się na granicy zadań, najlepiej razem z A7. Zmiana samego wysiłku jest tania.

### A7. Cache, kompakcja i ponowne użycie sesji

Po przerwie dłuższej niż czas życia cache (domyślnie 1 h na planie Petera, `cache_ttl_s` w konfiguracji) następna wiadomość czyta cały kontekst sesji od nowa.

- Obiekt sesji dostaje `ctx` (rozmiar kontekstu w tys. tokenów, z `usage` w API) i `cold: true`, gdy od ostatniej aktywności minęło więcej niż `cache_ttl_s`.
- `send_message` do sesji zimnej z `ctx` powyżej `cold_ctx_warn_k` (domyślnie 60) wysyła wiadomość i dodaje w wyniku `note` z kosztem. Nie odmawia.
- `compact_session(sid, focus)` wysyła `/compact <focus>`. Przeznaczone na koniec zadania, gdy sesja jest jeszcze ciepła.
- `reuse_session(sid, prompt, jira_key, model, effort)` wysyła `/clear`, ustawia model i wysiłek, czyści `stage` i `mr_url`, a potem wysyła nowe zadanie. Sesja zachowuje proces, katalog i uprawnienia. Tylko dla sesji `idle`.
- `handoff_session(sid, prompt)` dla dużej, zimnej sesji: prosi ją o notatkę przekazania w pliku scratch, zamyka ją i startuje nową w tym samym katalogu z tą notatką. Kosztuje jedną zimną turę zamiast każdej następnej.

Reguła dla orkiestratora: po `done` kończącym zgłoszenie wybiera `reuse_session` (ten sam komponent, następne zgłoszenie) albo `close_session`. Sesji nie zostawia się bezczynnej z dużym kontekstem.

### A8. Hook `Stop` jako sygnał końca tury

- Hook `Stop` (ten sam program `cc_tap_guard`) zapisuje do `~/.cc-tap/turns/<lokalne id>.json`: czas, `last_assistant_message` (po maskowaniu sekretów) i listę zadań w tle.
- Hook `Notification` z dopasowaniem `permission_prompt` zapisuje tam znacznik oczekiwania na zgodę.
- `wait_any` i `tick` najpierw sprawdzają te pliki, a zdarzenia z API czytają tylko dla sesji bez hooka albo dla szczegółów (narzędzia, blokady).
- Hook niczego nie blokuje i nie wypisuje nic do sesji. Jego błąd nie wpływa na sesję.

Efekt: koniec tury jest widoczny od razu, bez stronicowania zdarzeń; mniej zapytań do API.

### A9. Angielski między modelami

- Zasób `cc-tap://guide` i styl odpowiedzi ustalają: wiadomości orkiestrator-sesja i raporty są po angielsku.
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

### B2. Ustawienia sesji

| Klucz | Wartość | Po co |
| --- | --- | --- |
| `outputStyle` | `cc-tap-worker` | kontrakt odpowiedzi (B3) |
| `autoMemoryEnabled` | `false` | pamięć trzyma orkiestrator i Jira |
| `promptSuggestionEnabled` | `false` | podpowiedzi czyta tylko człowiek |
| `awaySummaryEnabled` | `false` | jak wyżej |
| `env.CLAUDE_CODE_SUBAGENT_MODEL` | `haiku` | tańsze subagenty |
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

| Makro | Argumenty | Co robi |
| --- | --- | --- |
| `/cc-tap-worker:spec` | klucz Jiry | czyta zgłoszenie, pisze specyfikację do pliku scratch |
| `/cc-tap-worker:implement` | klucz Jiry, ścieżka specyfikacji | gałąź, implementacja, testy |
| `/cc-tap-worker:mr` | - | commit, push, MR, oczekiwanie na pipeline |
| `/cc-tap-worker:qa` | - | wdrożenie na QA i test dymny |
| `/cc-tap-worker:review-fix` | - | czyta komentarze w MR i poprawia |
| `/cc-tap-worker:handoff` | - | notatka przekazania do pliku scratch |

Treść makr jest w repozytorium cc-tap (`cc_tap/worker/skills/`), więc zmienia się przez zwykły commit. `tagged()` nie dodaje znacznika nadawcy przed wiadomością zaczynającą się od `/`, bo polecenie musi stać na początku.

## Do sprawdzenia przez mostek, zanim powstanie reszta kodu

Od tych punktów zależy kształt implementacji. Każdy to jedno polecenie na Macu.

| Nr | Pytanie | Jeśli nie |
| --- | --- | --- |
| 1 | czy `claude --bg` przyjmuje razem `--model`, `--effort`, `--plugin-dir`, `--strict-mcp-config` i `--remote-control` | brakujące ustawienia przechodzą do `settings.json` |
| 2 | czy `outputStyle` z pliku `--settings` działa, a styl może pochodzić z wtyczki | styl trafia do `~/.claude/output-styles/` |
| 3 | czy wiadomość `/compact ...`, `/clear`, `/model ...`, `/effort ...` wysłana przez API sesji jest wykonywana jako polecenie | A6 `tune_session` i A7 ograniczają się do nowych sesji |
| 4 | czy po `/clear` sesja zachowuje ten sam identyfikator w API | `reuse_session` zwraca nowy uchwyt |
| 5 | czy makro z wtyczki uruchamia się z wiadomości przez Remote Control | makra stają się krótkimi hasłami rozwijanymi przez hook `UserPromptSubmit` |
| 6 | czy hook `Stop` w sesji w tle dostaje `last_assistant_message` | A8 zapisuje tylko czas końca tury |
| 7 | czy `usage` w API sesji podaje rozmiar kontekstu | `ctx` liczony z lokalnego transkryptu |

## Kolejność prac

1. Sprawdzenie siedmiu punktów powyżej.
2. A5, A1, A4: kształt wyników i narzędzi (same testy jednostkowe).
3. B1-B3 i A2: konfiguracja sesji i kontrakt odpowiedzi.
4. A6: model i wysiłek.
5. A8 i A3: hook `Stop` i `tick`.
6. A7 i B4: kompakcja, ponowne użycie, makra.
7. Aktualizacja `spec-v2.md` do stanu po scaleniu i synchronizacja kopii w Claude Docs.

Po każdym kroku test przez mostek na gałęzi.

## Pomiar

Przed krokiem 2 i po kroku 6 ten sam scenariusz: start sesji, jedno zadanie do MR, trzy odpytania stanu, zamknięcie. Mierzone: znaki opisów narzędzi, łączna liczba znaków wyników cc-tap, tokeny sesji roboczej z `usage`. Cel: wyniki cc-tap o połowę krótsze.

## Decyzje

| Nr | Decyzja | Ustalenie |
| --- | --- | --- |
| 1 | model i wysiłek | dwa osobne parametry; domyślnie `opus` i `medium` (Peter, 4 grudnia) |
| 2 | serwery MCP potrzebne sesjom roboczym | żadne; Jira i GitLab przez CLI. Na próbę, do korekty |
| 3 | pamięć automatyczna w sesjach roboczych | wyłączona. Na próbę, do korekty |
| 4 | lista i treść makr | lista z B4; treść spisze orkiestrator Petera na podstawie tego, co dziś zleca sesjom |
| 5 | usunięcie `wait_session` i `close_sessions` | tak |
| 6 | zakres angielskiego | tylko wiadomości orkiestrator-sesja i raporty; artefakty w języku projektu |
