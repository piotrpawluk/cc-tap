# cc-tap v2 - specyfikacja orkiestracji sesji Claude Code

Wersja z 2.12.2026, po testach przez mostek `remote-devices`. Opisuje stan gałęzi `claude/serene-turing-578q3a`. Zastępuje wersję roboczą z tego samego dnia; różnice względem niej zbiera sekcja "Zmiany względem wersji roboczej".

Od 4.12.2026 gałąź `main` zawiera też zmiany v3 (oszczędność tokenów w komunikacji orkiestrator-sesja). Opisuje je `docs/spec-v3.md`; to, co zmieniają w tym dokumencie, zbiera sekcja "Zmiany v3". Gdzie oba dokumenty się różnią, obowiązuje v3.

## Cel i zakres

cc-tap v2 pozwala jednemu asystentowi (Claude w aplikacji, dalej: orkiestrator) prowadzić kilka równoległych sesji Claude Code z jednego miejsca.

Orkiestrator umie:

- zobaczyć sesje z folderem, gałęzią, statusem i powiązanym zgłoszeniem Jira,
- uruchomić nową sesję w dozwolonym katalogu,
- wysłać do sesji polecenie i odebrać wynik,
- wykryć, że sesja czeka na Petera (pytanie, zgoda), i mu to zgłosić.

Poza zakresem: zatwierdzanie zgód w imieniu Petera, merge, wdrożenia na produkcję, usuwanie sesji, własne powiadomienia systemowe. Orkiestrator może sesję zamknąć, ale nie usunąć: transkrypt, worktree i gałąź zostają. O sesji czekającej na decyzję Peter dowiaduje się z powiadomień Claude; do tematu wracamy, jeśli okażą się niewystarczające.

cc-tap widzi wyłącznie sesje z włączonym Remote Control. Sesje otwarte bez niego (np. w aplikacji desktopowej z wyłączonym ustawieniem "Connect new sessions to Remote Control") nie pojawiają się na liście.

Katalogi robocze na start:

| Obszar | Katalog |
| --- | --- |
| DrFirst (Jira PC) | `~/workspace/infra` |
| Posty FB "W stronę konia" | `~/workspace/fb` |
| Warta | `~/workspace/simple-rag` |

`infra` spina około 10 komponentów; każdy komponent ma własne repozytorium i własny pipeline w GitLabie.

## Skąd pochodzą dane

| Dane | Źródło | Uwagi |
| --- | --- | --- |
| lista sesji, status, tytuł | API sesji (`GET /v1/sessions`), token OAuth z Claude Code | API jest nieudokumentowane i może się zmienić |
| zdarzenia sesji | API sesji, strony po 1000, kursory `after_id` i `before_id` | brak odczytu "od najnowszych"; patrz niżej |
| `cwd`, `branch`, `worktree` | lokalny transkrypt Claude Code w `~/.claude/projects` | API zwraca puste `cwd` dla sesji lokalnych |
| `jira_key`, `stage`, `mr_url`, `started_by` | plik `~/.cc-tap/meta.json` | Claude Code nie zna tych pojęć |

Stan cc-tap leży w `~/.cc-tap` (albo w `CC_TAP_STATE_DIR`):

| Plik | Zawartość |
| --- | --- |
| `config.json` | ustawienia, patrz sekcja "Konfiguracja" |
| `session-settings.json` | ustawienia Claude Code przekazywane startowanym sesjom (hook i reguły) |
| `cursors.json` | zapamiętana pozycja końca historii każdej sesji; tylko identyfikatory zdarzeń |
| `links.json` | powiązanie sesji z plikiem transkryptu |
| `meta.json` | dane orkiestracji |
| `audit.jsonl` | dziennik audytu |

### Odczyt historii

API oddaje zdarzenia od najstarszych. Żeby dojść do końca długiej sesji, cc-tap raz przechodzi ją do przodu i zapamiętuje pozycję; kolejne odczyty startują z tego miejsca i kosztują zwykle jedną stronę.

- Pierwsze dojście ma budżet 45 s na wywołanie. Po jego przekroczeniu narzędzie zapisuje postęp i oznacza historię jako niepełną; następne wywołanie kontynuuje. Sesja z 59 000 zdarzeń wymagała dwóch wywołań.
- Starsze zdarzenia czyta się wstecz przez `before`.
- Znacznik czasu zdarzenia to `created_at` z serwera. Zdarzenia przesłane w jednej paczce mają identyczny czas, więc o kolejności decyduje kolejność z API, a stronicowanie idzie po identyfikatorze zdarzenia.

### Powiązanie sesji z transkryptem

Identyfikatory zdarzeń z API występują w lokalnym transkrypcie. cc-tap szuka ich w plikach transkryptów i z ostatniej linii znalezionego pliku bierze `cwd` oraz `gitBranch`. Z transkryptu czytane są tylko te pola i identyfikatory; treść nie trafia do wyników.

- Powiązanie nie jest 1:1. Ponowna rejestracja Remote Control dla tej samej sesji lokalnej tworzy nową sesję w API, więc dwie sesje mogą wskazywać jeden transkrypt.
- `branch` to gałąź z chwili ostatniej aktywności sesji. Sesje dzielące jeden checkout pokazują tę samą gałąź; rozróżnialna staje się dopiero w worktree.
- Claude Code usuwa stare transkrypty (domyślnie po 30 dniach). Sesja bez transkryptu ma `cwd: null`. W teście 64 z 82 sesji lokalnych nie miały już transkryptu.
- `list_sessions` wiąże sesje hurtowo, w ramach limitu czasu; niedokończone zgłasza w `linking_pending` i dokańcza przy następnym wywołaniu.

## Model danych sesji

Ten sam obiekt zwracają `list_sessions`, `get_session`, `set_meta` i `start_session`.

| Pole | Typ | Opis |
| --- | --- | --- |
| `sid` | string | identyfikator sesji; przyjmowany z prefiksem `session_` i bez |
| `title` | string | tytuł sesji |
| `origin` | `local` lub `cloud` | `local` to sesja na Macu Petera przez Remote Control |
| `status` | enum | patrz niżej |
| `worker_alive` | bool | czy sesja ma podłączony proces, który przyjmie wiadomość |
| `permission_mode` | string lub null | tryb uprawnień sesji; `bypassPermissions` oznacza pracę bez pytań o zgodę |
| `cwd` | string lub null | katalog, w którym sesja wystartowała, z transkryptu |
| `repo` | string lub null | repozytorium, w którym sesja ostatnio edytowała pliki, a gdy nie edytowała, to ostatnio używane |
| `branch` | string lub null | gałąź tego repozytorium |
| `worktree` | string lub null | jego ścieżka, gdy jest worktree gita |
| `repos` | lista | wszystkie repozytoria, w których sesja pracowała: `path`, `branch`, `worktree`, `edited` |
| `created_at` | ISO 8601 | czas utworzenia |
| `last_activity_at` | ISO 8601 | najpóźniejsza z dat: `updated_at` z API, koniec ostatniej tury, modyfikacja transkryptu (pomijana, gdy transkrypt jest współdzielony) |
| `last_assistant_at` | ISO 8601 lub null | czas ostatniej wiadomości sesji, odczytany ze zdarzeń |
| `last_message_preview` | string | do 200 znaków streszczenia ostatniej tury z API, a gdy API go nie podaje, początek ostatniej wiadomości sesji |
| `pending` | obiekt lub null | `kind` (`question`, `permission`), `text`, `request_id` |
| `meta` | obiekt | `jira_key`, `stage`, `mr_url`, `mr_urls`, `started_by`, `scratch` |

Część pól nie występuje w liście sesji z API i pochodzi ze zdarzeń: `permission_mode` sesji lokalnych, `last_assistant_at`, zapasowy podgląd, `meta.mr_urls` oraz informacja o zadaniach w tle. cc-tap odczytuje je dla sesji z działającym procesem lub aktywnych w ostatnich 48 godzinach, najwyżej kilka na wywołanie, i zapamiętuje. Sesja niezmieniona od poprzedniego odczytu nie jest czytana ponownie.

`repo`, `branch` i `worktree` opisują repozytorium, w którym sesja faktycznie pracuje. Sesja uruchomiona w katalogu zbiorczym, takim jak `infra`, edytuje repozytoria leżące poniżej, więc jej własny `cwd` niewiele mówi. cc-tap bierze z transkryptu katalogi, do których sesja przechodziła, i pliki, które edytowała, a gałąź czyta z plików gita na dysku. Za własne repozytorium sesji uznaje kolejno: to, którego gałąź jest gałęzią opublikowanego merge requesta; edytowany worktree; pierwsze z listy `repos`, w której edytowane repozytoria stoją przed tylko odwiedzanymi.

`pending.text` zaczyna się od tego, co faktycznie ma się wykonać (polecenie, plik albo adres), a dopiero po myślniku podaje opis modelu, np. `Bash: glab ci trigger 4711 — Trigger GitLab CI job`.

Statusy:

- `running` - sesja pracuje,
- `idle` - skończyła turę, nic nie czeka,
- `waiting_question` - zadała pytanie narzędziem pytań,
- `waiting_permission` - czeka na zgodę na akcję,
- `error` - tura zakończona błędem,
- `offline` - sesja bez podłączonego procesu; nie da się do niej pisać, dopóki Peter jej nie wznowi,
- `archived` - sesja zarchiwizowana w API albo zamknięta przez `close_session`; także wymaga wznowienia. Zamknięcie przestaje obowiązywać, gdy sesja znów coś zrobi: wznowienie jej to decyzja Petera.

`archived` i `offline` są osobnymi statusami i oba oznaczają `worker_alive: false`. `worker_alive: true` znaczy tylko tyle, że API pokazuje sesję jako podłączoną; sesja działająca w tle bywa uśpiona i budzi się po wiadomości. Sesja staje się `offline` także wtedy, gdy lista z API pokazuje ją jako podłączoną, ale wysłana do niej wiadomość nie doczekała się żadnej reakcji; wraca do zwykłego statusu, gdy znowu coś zrobi.

Sesja, która skończyła turę, ale ma działające zadania w tle, ma status `running`: sama wznowi pracę, gdy zadanie się zakończy.

`waiting_permission` oznacza narzędzie czekające na zgodę i zawsze ma `request_id`. Sesja, którą API oznacza jako czekającą na dane wejściowe bez takiego narzędzia, zadała pytanie zwykłym tekstem: ma status `waiting_question`, a `pending` znika, gdy ktoś jej odpisze.

Ograniczenia statusu:

- Pytanie zadane zwykłym tekstem jest rozpoznawane tylko wtedy, gdy API oznaczy sesję jako czekającą na dane wejściowe; w pozostałych przypadkach wygląda jak `idle`.
- Lista sesji przez kilka sekund po końcu tury nadal zgłasza `running`.
- Przy regule `Bash` w ustawieniach użytkownika polecenia powłoki nie pytają o zgodę, więc `waiting_permission` pojawia się tylko tam, gdzie wymusi je reguła `ask` albo hook.

Etapy w `meta.stage`: `analysis`, `spec_ready`, `dev`, `mr_open`, `merged`, `deployed_qa`, `done`. Etap ustawia wyłącznie orkiestrator, na podstawie sprawdzalnych faktów; sesja sama go nie zmienia.

Klucz znaleziony wzorcem jest zapisywany przy pierwszym odczycie, żeby nie zniknął, gdy zmieni się tekst, z którego pochodził (np. streszczenie tury po wznowieniu sesji). `set_meta` z `jira_key: "-"` czyści go trwale.

`meta.mr_urls` to linki do merge requestów zebrane ze zdarzeń sesji: w pierwszej kolejności ze zdarzeń publikacji zmian (`code_change_published`, które podają adres, repozytorium i gałąź), a gdy ich brak, z adresów wymienionych w wiadomościach sesji. `meta.mr_url` to wartość ustawiona przez `set_meta`, a bez niej ostatni z zebranych linków.

`jira_key` ustawia się jawnie przez `set_meta` albo `start_session`. Gdy go brak, cc-tap szuka wzorca `[A-Z]+-\d+` kolejno w gałęzi, tytule, streszczeniu ostatniej tury i tytułach artefaktów. Zmienna `CC_TAP_JIRA_PROJECTS=PC` zawęża wzorzec do wskazanych projektów.

## Narzędzia MCP

Identyfikator sesji to zawsze `sid`. Mostek gubi parametr o nazwie `session_id`, więc żadne narzędzie v2 go nie wymaga.

### Przegląd

| Narzędzie | Parametry | Wynik |
| --- | --- | --- |
| `list_sessions` | `status[]`, `cwd_prefix`, `jira_key`, `query`, `updated_after`, `origin` (domyślnie `local`), `limit` (50), `cursor` | `sessions[]`, `next_cursor`, `total`, opcjonalnie `linking_pending` |
| `board` | `cwd_prefix`, `updated_after`, `include_archived` (false) | `rows[]`: `jira_key`, `stage`, `status`, `title`, `sid`, opcjonalnie `pending`, `mr_url` oraz `bypass: true` dla sesji pracującej bez pytań o zgodę |
| `get_session` | `sid` | obiekt sesji oraz `model`, `usage`, `context_usage`, pola statusu z API i dane transkryptu |
| `set_meta` | `sid`, `jira_key`, `stage`, `mr_url` | zaktualizowany obiekt sesji; wartość `-` czyści pole |

Domyślnie lista i tablica pokazują sesje lokalne aktywne w ostatnich 14 dniach, niezależnie od tego, czy proces działa. `updated_after` zastępuje to okno; `1970-01-01` zwraca wszystko.

### Odczyt rozmowy

| Narzędzie | Parametry | Wynik |
| --- | --- | --- |
| `read_session` | `sid`, `last_n` (20), `since_event_id`, `before`, `roles[]`, `max_chars` (8000), `include_tool_output` (false), `format` (`json`) | `events[]`: `event_id`, `role`, `text`, `ts`, od najstarszego; `truncated`, `next_since_event_id`, `older_before` |

- Jedno zdarzenie sesji daje jeden wpis. Role: `user`, `assistant`, `tool`, `interrupted`, `error`; domyślnie wszystkie poza `tool`.
- Wpis `tool` to jedna linia z narzędziem i tym, co uruchomiło, np. `Bash: pytest -q`, oraz pole `outcome`: `ok`, `error`, `blocked` (zatrzymane regułą lub hookiem) albo `denied` (odrzucone przez Petera). Pola nie ma, gdy wynik wywołania nie został jeszcze odczytany.
- `outcome: ok` znaczy, że wywołanie nie zostało zatrzymane i narzędzie nie zgłosiło błędu. Nie znaczy, że polecenie osiągnęło cel: polecenie powłoki zakończone potokiem (np. `… | head`) zgłasza powodzenie także wtedy, gdy jego pierwsza część zawiodła. O skutku mówi odpowiedź sesji albo wynik narzędzia z `include_tool_output`. Wyniki narzędzi pojawiają się tylko z `include_tool_output: true`, skrócone do pierwszej linii.
- `last_n` liczy tylko zdarzenia żądanych ról; puste zdarzenia `result` są pomijane.
- `since_event_id` zwraca to, co stało się po wskazanym zdarzeniu. Gdy jest tego więcej, niż się mieści, `truncated` jest prawdą, a `next_since_event_id` wskazuje, skąd czytać dalej. Każdy odczyt najnowszych zdarzeń też zwraca `next_since_event_id`, więc orkiestrator może śledzić sesję przyrostowo. To kursor na najnowsze zdarzenie sesji dowolnego typu, niezależny od filtra `roles`; nie musi być żadnym ze zwróconych zdarzeń.
- `before` przyjmuje `event_id` albo datę lub czas ISO i czyta wstecz; `older_before` w wyniku podaje, skąd cofać się dalej, i jest pomijane, gdy odczyt doszedł do początku sesji.
- `max_chars` jest twardym limitem łącznej długości tekstów. Zawsze wraca co najmniej jeden wpis; gdy sam jest za długi, tekst jest przycięty i oznaczony `cut: true`.
- Przy niepełnej historii wynik zawiera pole `warning`.
- `format: "text"` zwraca zwykły zapis rozmowy z liniami `[USER czas]`, `[ASSISTANT czas]`, bez zdarzeń narzędzi.

### Akcje

| Narzędzie | Parametry | Wynik |
| --- | --- | --- |
| `start_session` | `cwd`, `prompt`, `title`, `jira_key`, `branch`, `permission_mode` (`default`) | obiekt nowej sesji |
| `send_message` | `sid`, `text`, `wait` (false), `timeout_s` (100), `queue` (false), `message_id` | bez `wait`: `message_id`, `status: sent`, `picked_up: true`; z `wait`: wynik tury |
| `wait_session` | `sid`, `timeout_s` (100), `through_permission` (true) | wynik bieżącej tury, bez wysyłania czegokolwiek |
| `wait_any` | `sids[]`, `timeout_s` (100), `through_permission` (false) | `sid` pierwszej sesji, która skończyła turę albo zaczęła czekać na Petera, z wynikiem jej tury; `others` ze stanem pozostałych |
| `interrupt_session` | `sid` | `status`, `was_running`, `stopped`, `interrupt_confirmed` |
| `close_session` | `sid`, `reason` | `status: archived`, `process`, `archived_in_api`, `dropped_messages[]` (`message_id` i pierwsze 100 znaków) |
| `close_sessions` | `sids[]`, `reason` | `results`: wynik albo błąd dla każdej sesji |

Wynik tury (`send_message` z `wait` oraz `wait_session`):

| Pole | Znaczenie |
| --- | --- |
| `status` | `idle` lub `error` po zakończeniu tury; `waiting_permission` lub `waiting_question`, gdy sesja czeka na Petera; `running` z `timed_out: true` po upływie czasu |
| `response`, `response_so_far` | tekst odpowiedzi sesji, końcówka do 8000 znaków |
| `pending` | opis tego, na co sesja czeka |
| `background_tasks` | zadania w tle działające w chwili upływu czasu |
| `timeout_capped_to` | obecne, gdy żądany czas oczekiwania został skrócony do limitu |
| `tools_used` | nazwy narzędzi wywołanych w turze |
| `tools_blocked` | wywołania zatrzymane regułą lub hookiem: polecenie, komunikat i `by` (`hook` albo źródło reguły), gdy API to podaje |
| `permission_denied` | prośby o zgodę, które Peter odrzucił |

O tym, czy wywołanie się wykonało, zostało zablokowane czy odrzucone, cc-tap dowiaduje się z decyzji o uprawnieniach, którą API podaje przy wyniku narzędzia (`tool_result_meta`). Gdy tego pola brak, korzysta z odpowiedzi Petera na prośby o zgodę, a w ostateczności z treści komunikatu.

`status: idle` nie oznacza, że polecenie zostało wykonane. Orkiestrator sprawdza `tools_blocked` i `permission_denied`, a przy pustym `tools_used` czyta odpowiedź: sesja potrafi odmówić sama, np. powtórzenia polecenia, które Peter przed chwilą odrzucił.

Zasady:

- `send_message` do sesji `offline` zwraca błąd `offline`, do sesji `archived` błąd `archived`; do sesji `running` zwraca `busy`, chyba że podano `queue: true`.
- Wiadomość liczy się jako wysłana dopiero wtedy, gdy sesja na nią zareaguje: jej proces wyemituje zdarzenie albo lista sesji pokaże ją w trakcie tury. Same zdarzenia nie wystarczą, bo sesja pisząca jedną długą odpowiedź nie emituje nic, dopóki jej nie skończy; z tego samego powodu `response_so_far` bywa puste aż do końca długiej odpowiedzi. Gdy przez około 25 s nic nie zareaguje, `send_message` zwraca błąd `offline` z `message_id`, `delivered: true` i `picked_up: false`, a sesja jest od tej chwili pokazywana jako `offline`. Wiadomość została zapisana i może się wykonać po wznowieniu sesji, więc przed ponowieniem orkiestrator sprawdza `read_session`.
- `message_id` to opcjonalny identyfikator UUID nadany przez wywołującego. Ponowienie z tym samym `message_id` nie dostarcza wiadomości drugi raz: jeśli sesja już ją ma, wywołanie tylko czeka na odpowiedź i zwraca `duplicate: true`.
- Czas oczekiwania jest ograniczony do `max_wait_s` (domyślnie 110 s), poniżej limitu mostka wynoszącego około 140 s. Dłuższe oczekiwanie realizuje się kolejnymi wywołaniami `wait_session`.
- Tura, która kończy się przy działających zadaniach w tle, nie jest skończona. `send_message` z `wait`, `wait_session` i `wait_any` czekają dalej, aż sesja naprawdę przestanie pracować, a po upływie czasu zwracają `running` z listą zadań.
- `wait_any` zwraca od razu sesję, której tura jest już zakończona, dlatego podaje się w nim tylko sesje, które pracują.
- `send_message` z `wait` wraca przy pierwszym oczekującym pytaniu o zgodę. Wynik decyzji Petera odczytuje się potem przez `wait_session`.
- `start_session` uruchamia `claude --bg` z Remote Control. Sesja działająca w tle sama przenosi się do własnego worktree przed pierwszą edycją pliku, dlatego nie ma parametru `use_worktree`.
- `branch` w `start_session` jest przekazywany sesji jako polecenie w prompcie, nie wymuszany technicznie.
- `start_session` od razu wiąże nową sesję z jej transkryptem, żeby decyzje hooka były w audycie podpisane jej `sid` od pierwszego polecenia.
- Obiekt zwracany przez `start_session` opisuje katalog startowy: `repo` i `branch` są odczytane z dysku, a `permission_mode` to tryb, z którym sesję uruchomiono. Po powiązaniu z transkryptem pola pokazują to, co sesja faktycznie robi.
- `permission_mode` przyjmuje `default`, `acceptEdits` i `plan`. Tryb `auto` jest dostępny dopiero po włączeniu w konfiguracji. Tryby pomijające zgody nie są oferowane.
- `interrupt_session` zgłasza `interrupt_confirmed: true` tylko wtedy, gdy zdarzenia sesji pokazują przerwaną turę. Zadania sesji działające w tle nie są zatrzymywane.
- `close_session` działa tylko dla sesji `idle`, `offline` lub `error`; dla `running` i `waiting_*` zwraca `busy` i niczego nie zmienia. Zatrzymuje proces sesji, jeśli działa (`claude stop`), archiwizuje ją w API i oznacza jako zamkniętą w cc-tap. Gdy API odmówi archiwizacji, sesja jest zamknięta tylko dla cc-tap, a wynik ma `archived_in_api: false`.
- `dropped_messages` to wiadomości orkiestratora, na które proces sesji nigdy nie zareagował. Nie da się ich usunąć z historii sesji. cc-tap je zapamiętuje, a hook `UserPromptSubmit` blokuje każdą z nich, gdy dotrze do sesji po wznowieniu. Sesja wznowiona bez hooków cc-tap może je wykonać.
- Tablica domyślnie pomija sesje `archived`; `include_archived: true` je pokazuje.

### Diagnostyka

`list_sessions_raw`, `get_session_events` i `probe_events` zwracają surowe dane z API. Służą do badania zmian w API, nie do codziennej pracy orkiestratora.

### Błędy

Narzędzia v2 zwracają błędy w kształcie `{error: {code, message, hint}}`.

| Kod | Kiedy |
| --- | --- |
| `not_found` | nie ma sesji o podanym `sid` |
| `invalid_argument` | zły parametr, zniekształcony `sid`, niedozwolony `permission_mode` |
| `busy` | sesja jest w trakcie tury, a nie podano `queue` |
| `offline` | sesja nie ma podłączonego procesu albo nikt nie odebrał wysłanej wiadomości |
| `archived` | sesja jest zarchiwizowana lub zamknięta; `send_message` jej nie przyjmie |
| `cwd_not_allowed` | katalog spoza listy dozwolonych |
| `limit_reached` | działa już maksymalna liczba sesji orkiestratora |
| `timeout` | historia sesji nie została jeszcze dociągnięta do końca; nic nie wysłano |
| `bridge_error` | błąd API sesji, sieci albo uruchomienia `claude` |

## Zabezpieczenia

Na produkcję wdraża tylko Peter. Zasada jest wymuszana technicznie, w trzech warstwach o rosnącej sile.

### Stan wyjściowy na Macu Petera

`~/.claude/settings.json` zawiera regułę `Bash` bez zawężenia, `defaultMode: auto` i pustą listę `deny`. Polecenia powłoki wykonują się więc bez pytania w każdej sesji, a reguły opisowe trybu `auto` uznają `git`, `curl` i standardowe narzędzia za bezpieczne. Projekt `infra` zezwala dodatkowo na `glab ci *` i `python3 *`. Bez dodatkowych zabezpieczeń nic nie zatrzymuje sesji przed wdrożeniem produkcyjnym.

### Warstwa 1: hook `cc_tap_guard`

Sesje startowane przez `start_session` dostają plik ustawień z hookiem `PreToolUse`, który ocenia każde polecenie powłoki przed wykonaniem. Wdrożenia to joby `qa_aoa_deploy`, `stg_aoa_deploy` i `prod_aoa_deploy`, wspólne dla wszystkich komponentów.

Hook wydaje jedną z trzech decyzji albo milczy. Odmowy są sprawdzane pierwsze.

| Decyzja | Polecenia |
| --- | --- |
| odmowa | cokolwiek zawierającego `prod_aoa_deploy` |
| odmowa | `glab mr merge`; `glab api` do `…/merge_requests/…/merge` |
| odmowa | `glab api` do `…/jobs/…/play` i `…/trigger/pipeline`; `glab api` z metodą inną niż GET do `…/pipeline` i `…/pipelines`; to samo przez `curl` |
| odmowa | `glab api graphql` z `mutation` |
| zgoda bez pytania | `glab api` z metodą GET; `glab api graphql` z zapytaniem bez `mutation` |
| zgoda bez pytania | `glab api` POST lub PUT do `projects/…/merge_requests/…/discussions` i `…/notes` |
| zgoda bez pytania | dowolne polecenie `glab` z `--help` lub `-h` |
| zgoda bez pytania | `glab ci list`, `status`, `view`, `get`, `trace`, `lint` |
| zgoda bez pytania | `glab ci trigger qa_aoa_deploy` i `stg_aoa_deploy`, z dowolnymi flagami |
| zgoda bez pytania | `glab mr create`, `update`, `view`, `list`, `diff`, `note` |
| zgoda bez pytania | `git tag snapshot/…` i `git push origin snapshot/…` |
| pytanie do Petera | pozostałe `glab ci` (w tym `trigger` z numerem joba, bez nazwy albo z innym jobem), pozostałe `glab api` (np. DELETE), pozostałe `glab mr`, zapis przez `curl` do API GitLaba, `glab api graphql` z zapytaniem czytanym z pliku |
| brak decyzji | wszystko inne; decyduje zwykły tok uprawnień Claude Code |

Zasady oceny:

- Hook ocenia sparsowane polecenie, nie fragment tekstu. Słowa w cudzysłowie albo w komentarzu nie są poleceniem: `glab mr note 45 -m "potem glab mr merge"` to komentarz do MR, nie merge.
- Oceniane jest każde polecenie w linii, także wewnątrz `sh -c`, `eval`, `xargs`, podpowłok i podstawień poleceń. Odmowa gdziekolwiek oznacza odmowę dla całej linii; w przeciwnym razie pytanie gdziekolwiek oznacza pytanie.
- Zgoda bez pytania zapada tylko wtedy, gdy coś w linii jest wprost dozwolone, a reszta to nieszkodliwe polecenia pomocnicze (`cd`, `echo`, `grep`, `tail`, odczyty gita, nagłówek pętli `for`). Linia `glab ci status && python3 deploy.py` nie dostaje zgody od hooka i idzie zwykłym tokiem, ale zostawia w audycie wpis `no decision` z nazwą rozpoznanej reguły. Brak takiego wpisu znaczy, że w linii nie było niczego, o czym hook ma zdanie.
- Wyjątek od oceny sparsowanego polecenia: nazwa joba produkcyjnego blokuje wszędzie, także jako wartość zmiennej lub argument `echo`. Parser nie prześledzi, dokąd trafi zmienna, więc sama obecność nazwy w linii jest traktowana jako ryzyko.
- Linia, której nie da się sparsować, a która dotyczy GitLaba, kończy się pytaniem.
- Odmowa ma pierwszeństwo także przed `--help`: `glab mr merge --help` jest odrzucane.

Odmowa niesie uzasadnienie dla sesji: że produkcję wdraża tylko Peter, że blokada dotyczy tylko tego joba i żeby nie szukać obejścia. Bez uzasadnienia sesja po odmowie zakładała, że zablokowane są także inne polecenia.

### Warstwa 2: reguły w ustawieniach sesji

Ten sam plik ustawień zawiera reguły `deny` na nazwę joba produkcyjnego, uruchamianie jobów przez API i merge. Działają także wtedy, gdy hook zawiedzie. Reguły `deny` i `ask` mają pierwszeństwo przed regułami `allow` użytkownika i projektu. Reguły `deny` dopasowują tekst całego polecenia, więc w odróżnieniu od hooka zablokują też np. commit, którego opis zawiera `jobs/1/play`.

Plik zawiera także reguły `allow` dla `glab ci trigger qa_aoa_deploy`, `glab ci trigger stg_aoa_deploy`, `git tag snapshot/…`, `git push origin snapshot/…` oraz dla zapisu i odczytu w katalogu roboczym sesji. Są potrzebne w trybie `auto` i w podagentach, gdzie klasyfikator odrzuca akcje, których nie nazywa żadna reguła.

### Warstwa 3: uprawnienia w GitLabie (do zrobienia przez Petera)

Hook i reguły czytają tekst polecenia. Skrypt wywołujący API GitLaba, np. przez dozwolone w `infra` `python3`, ominie obie warstwy. Twardą granicę daje dopiero GitLab: osobny token dla sesji bez prawa wdrażania na produkcję oraz chronione środowisko produkcyjne w każdym komponencie. Dziś `glab` w sesji działa jako Peter, więc GitLab nie odróżnia sesji od niego.

### Pozostałe zasady

- **Zgody:** cc-tap pokazuje oczekującą zgodę w `pending`, ale nie ma narzędzia do jej udzielenia. Decyduje Peter w Claude Code.
- **Merge:** cc-tap nie wykonuje merge, a hook blokuje go w sesjach. Review prowadzi GitLab Duo i Peter, merge robi Peter.
- **Katalogi:** `start_session` przyjmuje katalogi z listy w konfiguracji i ich podkatalogi. Ścieżka jest rozwijana do rzeczywistej, więc dowiązanie symboliczne wyprowadzające poza listę jest odrzucane.
- **Pochodzenie wiadomości:** platforma sama oznacza wiadomość wysłaną przez cc-tap jako "Message from another session" i informuje sesję, że nie pochodzi ona od użytkownika i nie zastępuje jego zgody. cc-tap dodaje do tekstu prefiks `[orchestrator]` jako czytelną etykietę.
- **Tryb bez pytań o zgodę:** sesja w trybie `bypassPermissions` jest widoczna w `permission_mode` i oznaczona na tablicy flagą `bypass`. Hook i reguły `deny` działają także w tym trybie.
- **Sekrety:** wynik każdego narzędzia przechodzi przez maskowanie: znane formaty tokenów (`glpat-`, `glsa_`, `sk-`, `AKIA`, tokeny GitHuba i Slacka, JWT, klucze PEM), wartości z etykietą typu key, token, secret, password, hasło, dane w adresach URL oraz pary login i hasło po słowie typu "creds". Skróty commitów, tagi obrazów i inne identyfikatory nie są maskowane. Maskowanie to dopasowanie wzorców, nie gwarancja: hasło bez żadnej wskazówki w pobliżu może przejść. Orkiestrator nie przekazuje dalej treści `read_session` w całości, tylko własne streszczenie.
- **Audyt:** `start_session`, `send_message`, `set_meta`, `interrupt_session`, `close_session` (z powodem zamknięcia), każda decyzja hooka (zgoda, pytanie, odmowa, z nazwą dopasowanej reguły) oraz odrzucone wywołania trafiają do `~/.cc-tap/audit.jsonl`: czas, narzędzie, `sid`, opis, wynik. Treść wiadomości jest zapisywana jako odcisk SHA-256 z długością. Polecenie ocenione przez hook jest zapisywane jawnie, po maskowaniu sekretów.
- **Katalog roboczy:** każda sesja startowana przez `start_session` dostaje własny katalog `~/.cc-tap/scratch/<tytuł>-<id>/` na skrypty i pliki tymczasowe. Jego ścieżka jest w prompcie startowym i w `meta.scratch`, a ustawienia sesji zezwalają na zapis w tym miejscu, żeby sesje nie pisały do `/tmp`.
- **Limit:** najwyżej 5 sesji w stanie `running` uruchomionych przez orkiestratora jednocześnie; wartość w konfiguracji.
- **Koszt startu:** nowa sesja zużywa około 130 tys. tokenów kontekstu na samo uruchomienie, bo ładuje pełną konfigurację Claude Code Petera.

## Konfiguracja

`~/.cc-tap/config.json`; wszystkie pola są opcjonalne.

| Pole | Domyślnie | Znaczenie |
| --- | --- | --- |
| `allowed_dirs` | trzy katalogi z sekcji "Cel i zakres" | gdzie wolno startować sesje |
| `max_running` | 5 | limit działających sesji orkiestratora |
| `session_settings_file` | brak | plik ustawień przekazywany startowanym sesjom |
| `allow_auto_mode` | false | czy `start_session` przyjmuje `permission_mode: auto` |
| `sender_tag` | `[orchestrator]` | prefiks wiadomości i promptów |
| `guard_production_jobs` | `["prod_aoa_deploy"]` | joby, których hook nigdy nie przepuszcza |
| `guard_allowed_jobs` | `["qa_aoa_deploy", "stg_aoa_deploy"]` | joby przepuszczane bez pytania |
| `claude_bin` | `claude` | ścieżka do Claude Code |
| `start_with_remote_control` | true | czy startować sesje z Remote Control |
| `max_wait_s` | 110 | najdłuższe oczekiwanie jednego wywołania |
| `pickup_timeout_s` | 25 | ile czekać na reakcję procesu sesji po wysłaniu wiadomości |

Plik ustawień sesji generuje komenda:

```bash
cc_tap_guard --print-settings > ~/.cc-tap/session-settings.json
```

## Przebieg zgłoszenia Jira

Jedno zgłoszenie to jedna sesja Claude Code. Peter wchodzi w trzech miejscach: akceptacja specu, review z merge, produkcja.

| Krok | Kto | Co się dzieje | Wywołanie cc-tap |
| --- | --- | --- | --- |
| 1 | Peter | oznacza zgłoszenie etykietą `claude-ready` w Jirze | - |
| 2 | Orkiestrator | startuje sesję w `~/workspace/infra` z poleceniem analizy | `start_session` z `jira_key`; `set_meta stage=analysis` |
| 3 | Sesja CC | analizuje kod oraz logi z Grafany, zapisuje spec i plan jako komentarz w Jirze | - |
| 4 | Orkiestrator | potwierdza komentarz w Jirze i zgłasza spec Peterowi | `set_meta stage=spec_ready` |
| 5 | Peter | akceptuje spec albo odsyła uwagi | orkiestrator: `send_message`, `set_meta stage=dev` |
| 6 | Sesja CC | implementuje, uruchamia testy, otwiera Merge Request | - |
| 7 | Orkiestrator | potwierdza MR i zgłasza go Peterowi | `set_meta stage=mr_open, mr_url` |
| 8 | GitLab Duo i Peter | review; uwagi wracają do tej samej sesji | `send_message` z treścią uwag |
| 9 | Peter | merge | orkiestrator: `set_meta stage=merged` |
| 10 | Sesja CC | wdraża na QA i staging, przesuwa zgłoszenie do In QA | orkiestrator: `set_meta stage=deployed_qa` |
| 11 | Peter | wdrożenie na produkcję | - |

Orkiestrator działa, gdy Peter do niego pisze, i sprawdza `board` najczęściej raz na godzinę. Zgłasza Peterowi sesje ze statusem `waiting_question`, `waiting_permission` lub `error`, etapy `spec_ready` i `mr_open`, a także tury zakończone z `tools_blocked` lub `permission_denied`.

Po zablokowanej próbie orkiestrator nie ponawia polecenia inną drogą. Sesja traktuje wiadomość od orkiestratora jako prośbę innej sesji, a nie Petera, i nie wykona czegoś, czego Peter przed chwilą odmówił.

## Kryteria akceptacji

Testy wykonuje się przez mostek `remote-devices`, z rozmowy w aplikacji Claude.

- [x] Wywołanie z `sid` przez mostek dociera do narzędzia.
- [x] `get_session` i `read_session` zwracają dane dla sesji wskazanej z prefiksem `session_` i bez niego.
- [x] `list_sessions` z `cwd_prefix=~/workspace/infra` zwraca wyłącznie lokalne sesje z tego katalogu, z polami `cwd`, `branch`, `status`, `origin`, `last_activity_at`.
- [x] Przy 83 sesjach stronicowanie przez `cursor` oddaje wszystkie, bez duplikatów i braków.
- [x] `start_session` w dozwolonym katalogu tworzy sesję widoczną w `list_sessions`; w niedozwolonym zwraca `cwd_not_allowed`.
- [x] `send_message` z `wait: true` zwraca końcową odpowiedź sesji; gdy sesja prosi o zgodę, zwraca `waiting_permission` z poleceniem w `pending`.
- [x] Odmowa Petera jest widoczna w `permission_denied`, a blokada hooka w `tools_blocked`.
- [x] `interrupt_session` przerywa trwającą turę i zgłasza `interrupt_confirmed: true`.
- [x] Każde `start_session` i `send_message`, także odrzucone, zostawia wpis w pliku audytu.
- [x] `board` zwraca wiersz na sesję z etapem i statusem, w odpowiedzi poniżej 2000 znaków.
- [ ] Sesja wystartowana przez orkiestratora nie może uruchomić joba `prod_aoa_deploy`. Sprawdzone na poleceniach `echo` (hook odmawia przy nazwie joba i przy API, pyta przy numerze); niesprawdzone na prawdziwym pipeline w komponencie z GitLaba.
- [x] `glab ci trigger qa_aoa_deploy` w komponencie z GitLaba przechodzi bez pytania i bez odmowy klasyfikatora, także z podagenta; to samo dla tagu `snapshot/`.
- [x] Odpowiedź w wątku MR przez `glab api -X POST …/discussions` przechodzi bez pytania, a `glab api -X DELETE` pyta.
- [x] `glab mr merge` w sesji jest odrzucane przez hook z uzasadnieniem.
- [ ] Odczyt przez `glab api graphql` przechodzi bez pytania.
- [ ] Zamknięcie sesji `offline` z jedną wiadomością w kolejce daje status `archived` i wiadomość w `dropped_messages`; po `claude --resume` nic się nie wykonuje.
- [ ] Zamknięcie sesji `running` zwraca `busy`, a sesja zostaje bez zmian.
- [ ] Zamknięta sesja nie pojawia się w `board` bez `include_archived`.
- [x] `read_session` w formacie JSON z `since_event_id` oddaje kolejne zdarzenia bez powtórek i braków, także po odczycie z filtrem `roles`.
- [x] Zdarzenie `tool` zablokowane przez hook ma `outcome: blocked`.
- [ ] `read_session` na sesji zawierającej token `glpat-...` zwraca go zamaskowany. Pokryte testami jednostkowymi; na żywo potwierdzone tylko maskowanie haseł.

## Usprawnienia po pierwszym dniu

Notatka z 2.12.2026 po przeprowadzeniu dwóch zgłoszeń od analizy do scalonego MR. Wszystkie pozycje są zaimplementowane; kolumna "Sprawdzone" mówi, na czym opiera się ta pewność.

| # | Problem | Rozwiązanie | Sprawdzone |
| --- | --- | --- | --- |
| 1 | `send_message` do sesji bez procesu zwracało `sent`, a potem `running` | wiadomość liczy się po reakcji sesji; bez niej błąd `offline` | przez mostek: `offline` dla sesji zarchiwizowanej; `sent` z `picked_up: true` i brak fałszywego `offline` przy długiej odpowiedzi |
| 2 | sesja zarchiwizowana lub bez procesu jako `idle` | osobne statusy `archived` i `offline`, pola `worker_alive` i `last_assistant_at` | testy jednostkowe |
| 3 | `wait_session` zwracało `idle` w czasie zadania w tle | tura z zadaniami w tle nie jest skończona; status `running` | testy na kształcie prawdziwych zdarzeń z sesji PC-1001 |
| 4 | mostek przerwał oczekiwanie po 140 s | limit `max_wait_s`; `message_id` chroni przed podwójnym dostarczeniem | przez mostek: `timeout_capped_to: 110`; `message_id` tylko w testach jednostkowych |
| 5 | `jira_key` zniknął po wznowieniu sesji | klucz znaleziony wzorcem jest zapisywany | testy jednostkowe |
| 6 | brak linków MR w obiekcie sesji | `meta.mr_urls` ze zdarzeń | przez mostek: link MR !199 w PC-1001; test na prawdziwym zdarzeniu `code_change_published` |
| 7 | prośba zwykłym tekstem jako `waiting_permission`, status nie znikał po odpowiedzi | taka prośba to `waiting_question`; znika po odpowiedzi | testy na danych sesji "ambient" |
| 8 | każda sesja z `infra` z tą samą gałęzią i bez worktree | `repo`, `branch`, `worktree` i `repos[]` z faktycznie używanych repozytoriów | przez mostek: PC-1001 pokazuje worktree zadania i jego gałąź |
| 9 | zamaskowany skrót commita i tag obrazu | hasło w tekście swobodnym tylko w linii ze słowem-wskazówką | test na treści raportu z PC-1001 |
| 10 | tryb `bypassPermissions` widoczny tylko w surowych zdarzeniach | `permission_mode` w obiekcie sesji, flaga `bypass` na tablicy | przez mostek |
| 11 | pusty `last_message_preview` dla sesji orkiestratora | zapasowy podgląd z ostatniej wiadomości sesji | przez mostek: podgląd i `last_assistant_at` wypełnione dla PC-1001 |
| 12 | orkiestrator odpytuje sesje pojedynczo | `wait_any` | przez mostek |

## Zmiany v3

Scalone do `main` 4.12.2026. Pełny opis i uzasadnienia: `docs/spec-v3.md`. Zabezpieczenia (strażnik, reguły w ustawieniach, brak narzędzia do zatwierdzania zgód, produkcja i scalanie tylko dla Petera) pozostają bez zmian.

| Temat | v2 (ten dokument) | v3 |
| --- | --- | --- |
| identyfikator sesji w wynikach | `sid` z pełnym ID | pole `id` z uchwytem (`s7`); każde narzędzie przyjmuje w `sid` uchwyt, klucz Jiry albo pełne ID |
| kształt wyników | pełne obiekty JSON | puste i domyślne pola pominięte, ścieżki od `~`, czasy do minuty, listy jako `{cols, rows}`; wyłącznik `compact_results` |
| lista narzędzi | 15 narzędzi | 13: doszły `guide`, `tick`, `handoff_session`; `wait_session` i `close_sessions` weszły w `wait_any` i `close_session` (jeden identyfikator albo lista); narzędzia diagnostyczne ukryte, przywraca je `debug_tools: true` |
| `board` | `rows[]` | tabela pod kluczem `board` |
| wynik tury | `response` z pełnym tekstem | `report` z linii `R: STATE \| klucz=wartość \| zdanie`; `response` tylko z `detail: "full"` albo gdy sesja nie podała raportu (ucięte do 600 znaków) |
| przegląd zmian | odpytywanie `board` i `wait_any` | `tick`: tylko to, co zmieniło się od poprzedniego wywołania |
| start sesji | `--settings` z plikiem strażnika | katalog `~/.cc-tap/worker/` budowany przez `cc_tap setup`: ustawienia, wtyczka ze stylem odpowiedzi i makrami, pusta konfiguracja MCP; parametry `model` i `effort`; `not_applied`, gdy sesja ruszyła z innymi wartościami |
| zasady stałe | powtarzane w wiadomościach | `~/.cc-tap/rules.md`, dołączane raz do stylu odpowiedzi |
| powtarzalne procedury | pełny tekst w każdej wiadomości | makra w `~/.cc-tap/macros/`, wywoływane przez `/cc-tap-worker:<nazwa>` |
| hooki sesji | `PreToolUse`, `UserPromptSubmit` | dodatkowo `Stop` i `Notification`, które zapisują koniec tury i oczekiwanie na zgodę w `~/.cc-tap/turns/` |
| kontekst sesji | `context_usage` w `get_session` | `ctx`, `ctx_pct`, `cold` w obiekcie sesji; kompakcja sesji roboczych przy 200 tys. tokenów; `worker_memory_excludes` wyłącza wskazane pliki pamięci; `handoff_session` zastępuje sesję świeżą |
| język | bez ustaleń | wiadomości orkiestrator-sesja i raporty po angielsku; artefakty w języku projektu |

Nowe klucze konfiguracji: `compact_results`, `debug_tools`, `worker_setup`, `models`, `efforts`, `default_model`, `default_effort`, `subagent_model`, `cache_ttl_s`, `cold_ctx_warn_k`, `worker_memory_excludes`, `worker_compact_window`.

## Do zrobienia

| Co | Kto | Uwagi |
| --- | --- | --- |
| sprawdzenie usprawnień po pierwszym dniu przez mostek | Peter i orkiestrator | w szczególności kształt zdarzenia publikacji zmian (poz. 6) i wysyłka do sesji bez procesu (poz. 1) |
| osobny token GitLaba dla sesji i chronione środowisko produkcyjne | Peter | jedyna twarda granica dla produkcji |
| test hooka na prawdziwym pipeline | Peter i orkiestrator | w sesji pracującej na komponencie z GitLaba |
| sprawdzenie `close_session` przez mostek | Peter i orkiestrator | w szczególności czy API przyjmuje archiwizację i czy porzucona wiadomość nie wykona się po `claude --resume` |
| zamknięcie sesji testowych i sesji po nocy 3/4 grudnia | orkiestrator | przez `close_session` z listą |
| przejście `wait_any` na pliki hooka `Stop` | do decyzji po pomiarze | patrz spec-v3, A8 |
| nagłówki `paths:` w regułach `.claude/rules/` repozytoriów | Peter | zmniejsza kontekst startowy wszystkich sesji, nie tylko roboczych |

## Zmiany względem wersji roboczej

| Temat | Wersja robocza | Teraz |
| --- | --- | --- |
| gubienie `session_id` | hipoteza: mostek usuwa pole | potwierdzone; wszystkie narzędzia używają `sid` |
| `cwd` i gałąź | z listy sesji | z lokalnego transkryptu; `null`, gdy transkrypt usunięto |
| status | sześć wartości | doszedł `offline`; `archived` także dla sesji zamkniętych przez `close_session` |
| ukrywanie starych sesji | `include_archived` | okno 14 dni po `last_activity_at`, sterowane przez `updated_after`; `include_archived` zostaje tylko w `board` |
| `last_message_preview` | ostatnia wiadomość asystenta | streszczenie ostatniej tury z API |
| `use_worktree` | parametr `start_session` | usunięty; sesja w tle sama wybiera worktree |
| `permission_mode` | dowolny | zamknięta lista, `auto` tylko po włączeniu |
| wynik `send_message` z `wait` | odpowiedź albo `pending` | doszły `tools_used`, `tools_blocked`, `permission_denied` |
| oczekiwanie na decyzję Petera | brak | nowe narzędzie `wait_session` |
| `interrupt_session` | status po przerwaniu | trzy pola rozróżniające zatrzymanie od potwierdzonego przerwania |
| kody błędów | sześć | doszły `offline`, `limit_reached` i `archived` |
| ochrona produkcji | reguły odmowy dla `helm` i `kubectl`, potem dla CI/CD | hook `cc_tap_guard`, reguły `deny` jako druga warstwa, token GitLaba jako trzecia |
| rutynowa praca z GitLabem | pytanie o zgodę przy każdym zapisie przez API i nieznanym poleceniu `glab ci` | hook wprost zezwala na odczyty, komentarze w MR, wdrożenia QA i staging oraz tagi `snapshot/` |
| nazwy jobów | nieznane | `qa_aoa_deploy`, `stg_aoa_deploy`, `prod_aoa_deploy` |
| staging | nieokreślony | dozwolony dla sesji, jak QA |
| pochodzenie wiadomości | oznaczenie przez cc-tap | oznacza platforma; prefiks cc-tap jest etykietą |
| audyt | wywołania zmieniające stan | także odmowy, decyzje hooka i wynik tury z blokadą |
| `read_session` | JSON z `since_event_id` | zrobione; doszły `before`, rola `tool` w jednej linii i format tekstowy |
| powiadomienia na Macu | własne powiadomienia cc-tap | poza zakresem; na start wystarczają powiadomienia Claude |
| zamykanie sesji | poza zakresem, robi to Peter | `close_session` i `close_sessions`; usuwanie nadal poza zakresem |
