# Desktop web pacfs

Il desktop è un esempio di integrazione tra un VFS condiviso e un'applicazione
in iframe. Una pagina principale avvia il worker VFS, gestisce le impostazioni
e apre le finestre PyTerm in WinBox. Prima di mostrare il prompt, il worker
Python di ogni terminale proietta sotto `/virtual` l'export assegnato dalla
pagina padre. [PyTerm](https://github.com/74m15/pyscript-python-terminal) · [WinBox](https://nextapps-de.github.io/winbox/)

- [Preparazione e avvio](#preparazione-e-avvio)
- [Uso del desktop](#uso-del-desktop)
- [Mandelbrot Explorer](#mandelbrot-explorer)
- [Esplora file](#esplora-file)
- [VFS Speed](#vfs-speed)
- [FSmove](#fsmove)
- [Configurazione del VFS](#configurazione-del-vfs)
- [Google Drive e OneDrive](#google-drive-e-onedrive)
- [Struttura dell'esempio](#struttura-dellesempio)
- [Risoluzione dei problemi](#risoluzione-dei-problemi)
- [Aggiungere applicazioni e programmi](estensione.md)

## Preparazione e avvio

Servono Python con `pip` e un browser con supporto JSPI per il profilo
HTTP statico. La preparazione predefinita scarica gli asset pubblici da
GitHub e jsDelivr senza autenticazione. Il browser carica Pyodide 314.0.7
da jsDelivr per impostazione predefinita.

Dalla radice del repository:

```sh
python -m examples.desktop.prepare
python -m http.server 8766 --bind 127.0.0.1
```

Apri `http://127.0.0.1:8766/examples/desktop/`. Mantieni l'origine esatta
usata dal browser, soprattutto se configuri OAuth o vuoi ritrovare le
preferenze e i dati IndexedDB. Cambiare porta oppure passare da
`127.0.0.1` a `localhost` cambia l'origine.

[prepare.py](prepare.py) scarica e verifica gli archivi pubblici delle
revisioni fissate di PyTerm e Mandelbrot Explorer. Le copie integrate
sono generate in `dist/desktop/pyterm/` e `dist/desktop/mandelbrot/`.
Scarica inoltre WinBox, Tailwind, Lucide e zip.js in `dist/desktop/vendor/`,
verificando i checksum dichiarati nello script. Puoi riusare un checkout
locale pulito alla stessa revisione con
`python -m examples.desktop.prepare --terminal-checkout /percorso/PyTerm`.
Lo stesso comando costruisce e verifica la wheel di `pacfs` in `dist/`.
Il desktop ne legge il nome da `dist/desktop/build.json`. Tieni le
personalizzazioni in `examples/desktop/`, perché la preparazione può
riscrivere i file generati.
Genera anche l'archivio eseguibile `dist/desktop/vfs-speed.zip`.

| Query della pagina desktop | Uso |
| --- | --- |
| `?pyodide=/percorso/pyodide.mjs` | Carica una distribuzione Pyodide ospitata da te. Mantieni i file del runtime e il catalogo dei pacchetti della stessa versione. |
| `?wheel=/percorso/pacfs-0.1.0-py3-none-any.whl` | Carica una wheel alternativa di `pacfs`. Usa moduli JavaScript compatibili con quella wheel. |

### Profili browser

| Profilo | Avvio | Accesso a `/virtual` |
| --- | --- | --- |
| Server HTTP statico | `python -m http.server 8766 --bind 127.0.0.1` | Adapter Python con JSPI su `MessagePort`. |
| Server con isolamento cross-origin | `python -m examples.service.serve --isolated` | Mount Emscripten quando il worker può usare memoria condivisa. |

`pacfs` sceglie la modalità in base alle capacità del worker. Usa il
profilo statico come punto di partenza per il login con popup. Le policy
di isolamento possono influire sulla comunicazione con la finestra OAuth.
La [guida al servizio VFS](../../docs/servizio-vfs.md#worker-pyodide-con-mount-trasparente)
descrive requisiti e limiti delle due modalità.

In **Impostazioni → Servizio VFS**, **Canale del servizio** mostra il
`MessagePort` usato dal desktop per comunicare con il worker VFS.
**Proiezione `/virtual`** mostra la modalità confermata dai terminali
connessi. In modalità `SharedArrayBuffer`, le richieste passano ancora
su `MessagePort` e il worker client attende le risposte in memoria
condivisa. Il fallback mostra `MessagePort (JSPI)`.

## Uso del desktop

Apri **PacOS** dalla barra superiore per avviare **Terminale**,
**Impostazioni**, **Esplora file**, **VFS Speed**, **FSmove** o
**Mandelbrot Explorer**.
Il menu Avvio mostra l'icona e il nome di ogni applicazione.
Le finestre massimizzate occupano l'area sotto la barra. Seleziona il
pulsante di una finestra aperta per richiamarla e darle il focus. Ogni
avvio di **Terminale** apre una nuova finestra numerata.

Con il tasto destro, un tocco lungo o **Maiusc+F10** sul pulsante della
finestra, apri il menu **Riduci a icona**, **Ripristina**, **Ingrandisci**
e **Chiudi**. **Ripristina** riporta la finestra alla posizione e alle
dimensioni normali. L'orologio usa l'ora locale in formato 24 ore.

### Sfondo

Apri **Impostazioni → Sfondo** e scegli **Tramonto sul mare**, **Alba sulla
costa**, un URL HTTP(S) oppure **Solo colore**. La palette offre 16 colori.
Quando usi un'immagine, il colore rimane visibile nelle aree che l'immagine
non copre.

| Adattamento | Risultato |
| --- | --- |
| Dimensioni originali | Mostra l'immagine centrata alla scala originale. |
| Copri il desktop | Riempie tutta l'area, con possibile ritaglio. |
| Mostra tutta l’immagine | Adatta l'immagine all'area preservando tutta l'inquadratura. |
| Ripeti | Ripete l'immagine alla scala originale. |

Una modifica allo sfondo si applica subito. Il browser deve poter caricare
l'URL personalizzato, anche secondo le policy del profilo scelto.

### Terminale

Per provare l'accesso al VFS, apri **Terminale** e scrivi un file sul mount
IndexedDB predefinito.

```python
import os
from pathlib import Path

os.chdir("/virtual/documenti")
path = Path("prova.txt")
path.write_text("Ciao dal desktop", encoding="utf-8")
path.read_text(encoding="utf-8")
```

Apri un secondo terminale e leggi `/virtual/documenti/prova.txt`. Ogni
finestra ha il proprio interprete e la propria directory corrente. Le
finestre accedono al VFS condiviso tramite i rispettivi export.

Il codice può continuare a usare i percorsi interni di PyTerm, come
`/storage/browser`. I percorsi sotto `/virtual` passano invece al servizio
del desktop. Dopo `os.chdir()` i percorsi relativi usano la directory
scelta. Per vedere dove ti trovi usa `os.getcwd()`.

## Mandelbrot Explorer

La preparazione predefinita include Mandelbrot Explorer. Per riusare i
sorgenti locali, indica un checkout pulito al commit
`f8a6e041742f47bcfcf70b9e120ae028a70f6aef`.

```sh
python -m examples.desktop.prepare --mandelbrot-checkout /percorso/mandelbrot-set-explorer
```

Apri **PacOS → Mandelbrot Explorer** per esplorare il frattale con zoom,
cronologia, palette e rendering CPU o WebGL. Se la finestra è già aperta,
la voce di menu la riporta in primo piano. Usa **Download PNG** per scaricare
l'immagine o **Save PNG as…** per scegliere una destinazione nei browser
che offrono il selettore di salvataggio. [Repository di Mandelbrot Explorer](https://github.com/74m15/mandelbrot-set-explorer)

## Esplora file

Apri **Esplora file** dal desktop o dal menu **PacOS**. Espandi le cartelle
nell'albero a sinistra e seleziona un percorso nell'albero o nella barra
sopra i contenuti. La parte destra offre le viste **Elenco**, **Icone
piccole** e **Icone grandi**, con icone di tipo Lucide e una generica per
le estensioni sconosciute. **Aggiorna** rilegge la cartella e i rami
espansi, anche dopo modifiche da PyTerm o da un altro client.

Spunta gli elementi per selezionarli. **Proprietà** mostra nome,
percorso, tipo e, quando disponibili, dimensione e versione. **Anteprima**
apre immagini, audio e video riproducibili dal browser fino a 32 MiB e
i primi 64 KiB di testo e codice. HTML e SVG si vedono come sorgente.

- Apri una cartella di un mount scrivibile, per esempio `/documenti`.
  **Carica file** accetta più file. **Carica cartelle** usa il selettore
  del browser. Puoi anche trascinare più file e cartelle insieme sui
  contenuti. Il trascinamento con supporto alle directory e il selettore
  nativo includono le cartelle vuote. Il selettore HTML di ripiego ricava
  la struttura dai file che il browser consegna.
- Per ogni ZIP caricato scegli **Carica ZIP**, **Estrai** o **Salta**.
  L'estrazione mantiene la struttura in una sottocartella con il nome
  dell'archivio. Accetta fino a 20.000 voci e 4 GiB di dati decompressi.
  I file esistenti vengono conservati e gli errori compaiono nel riepilogo.
- **Scarica** salva direttamente un solo file. Una cartella o una
  selezione multipla genera un unico ZIP. Con il selettore di salvataggio
  compatibile il download viene scritto direttamente sul disco. Nei browser
  che usano il download standard, il file o lo ZIP viene assemblato in
  memoria prima di essere consegnato al browser.

I trasferimenti passano a blocchi sul collegamento al VFS. La barra di
avanzamento indica il file corrente e avanza via via che arrivano i blocchi.
Le cartelle e i file completati prima di un errore restano disponibili.

## VFS Speed

Apri **PacOS → VFS Speed**. Scegli
20, 50, 100, 200, 500 o 1.000 ripetizioni **per ramo** e premi **Start**.
L'app parte da 20 ripetizioni e misura `/work` e `/documenti` in sequenza.
Richiede che entrambi i rami siano disponibili in scrittura, con radice
`/` in **Impostazioni → Servizio VFS → Accesso delle applicazioni**.

Ogni ripetizione crea una cartella di lavoro e, per ciascuna delle cinque
taglie (4 kB, 40 kB, 400 kB, 4 MB e 40 MB), scrive un file, ne verifica i
metadati e la presenza nell'elenco, legge tutti i byte e lo cancella. I
trasferimenti usano i blocchi del VFS. I cruscotti mostrano l'avanzamento
totale e per ramo e la media, sul tempo di lavoro di ciascun ramo, di
letture, scritture e operazioni al secondo. Una lettura o scrittura conta
come un'operazione sul file intero. I blocchi aggiornano la percentuale
durante il trasferimento. La preparazione dei rami e la pulizia finale
sono escluse dalle misure.

**Stop** attende l'operazione RPC in corso, interrompe il carico e rimuove
le sottocartelle `.pacfs-speed-…` della sessione. La pulizia avviene anche
al completamento, in caso di errore, alla chiusura della finestra e prima
dell'arresto del servizio VFS dalle impostazioni. Se il browser o il
worker viene terminato forzatamente, un backend persistente può conservare
la cartella temporanea.

### VFS Speed in PyTerm

La versione Python misura `/work` e `/documenti` tramite l'API VFS
diretta su MessagePort. `--mode projection` misura gli stessi rami tramite
le API standard Python su `/virtual/work` e `/virtual/documenti`.
Entrambe le modalità usano la radice e i permessi dell'export del terminale.

Il cruscotto VT100 usa colori distinti per l'avanzamento totale, i singoli
rami e lo stato dell'esecuzione. Mostra le medie per ramo e stampa un
riepilogo al termine. **Stop** o **Ctrl+C** interrompono il test e fanno
partire la pulizia.

Dopo aver preparato gli asset, scarica lo ZIP nel filesystem del terminale.
Il percorso è relativo al worker PyTerm e funziona anche se PacOS è servito
da un sottopercorso.

```python
from js import URL, location
from pathlib import Path
from pyodide.http import pyfetch

response = await pyfetch(URL.new("../vfs-speed.zip", location.href).href)
response.raise_for_status()
Path("/tmp/vfs-speed.zip").write_bytes(await response.bytes())
run("/tmp/vfs-speed.zip")
```

Il valore predefinito è 20 ripetizioni per ramo. Puoi scegliere qualunque
intero positivo con `--iterations` o `-n`.

```python
run("/tmp/vfs-speed.zip", "--iterations", "50")
run("/tmp/vfs-speed.zip", "--mode", "projection", "--iterations", "50")
```

Se il terminale usa SharedArrayBuffer in un browser senza JSPI, avvia il
programma con `await run(...)`.

## FSmove

Apri **PacOS → FSmove** per copiare il contenuto di una cartella VFS in
un'altra. Indica i due percorsi assoluti o apri i selettori dell'albero.
Nella selezione della destinazione, **Nuovo folder** crea una
sottocartella della cartella evidenziata. La destinazione deve trovarsi
fuori dalla sorgente.

**Start** legge i metadati di un massimo di 15 cartelle in parallelo e
mostra quante cartelle e file ha rilevato, con il volume dei dati noto
finora. Tieni aperta l'app mentre prepara l'inventario. Quando salva
l'inventario in `/documenti/FSmove`, avvia tre file indipendenti e
adatta il parallelismo alla velocità osservata, fino a dieci file.
Appena si libera un posto avvia il file successivo. Le cartelle vengono
predisposte prima dei propri file. I trasferimenti con file grandi o di
dimensione ignota usano fino a tre posti. Il servizio limita a 48 MiB la
dimensione cumulativa dei file piccoli in preparazione. In caso di
HTTP 429 riduce la coda a un file e rispetta `Retry-After` quando disponibile.

Per provare l'opzione **Upload in batch su OneDrive (sperimentale)**,
selezionala prima di avviare la copia. Raggruppa i file da 64 a 512 KiB
in richieste con al massimo otto file e 2 MiB di contenuto prima della
codifica Base64url. Se Graph rifiuta il batch come non supportato, FSmove
passa ai `PUT` individuali. Il log riporta in `batchedFiles` i file
confermati in batch. Il cruscotto mostra anche i file completati al
secondo per confrontare due esecuzioni.

Il servizio VFS riutilizza temporaneamente gli elenchi delle cartelle già
lette e trasferisce il contenuto al suo interno, senza codificarlo in Base64
tra il servizio e FSmove. L'inventario salva gli ID di file e cartelle
per Google Drive e OneDrive. Durante la copia il servizio usa gli ID
per accedere agli elementi e verifica percorso e revisione.
Le copie salvate con una versione precedente riprendono dallo stesso
checkpoint e usano i percorsi per le voci prive di ID.

Su OneDrive, FSmove associa le cartelle della sorgente ai percorsi di
destinazione e riusa gli ID delle cartelle appena create o ritrovate.
Il servizio tenta la creazione con protezione dalle sovrascritture.
Quando OneDrive segnala un conflitto, legge l'elemento per nome e
propone le opzioni disponibili.

Per i file binari di grandi dimensioni con
destinazione OneDrive, lettura e upload procedono in parallelo con
frammenti da 10 MiB e una coda di un frammento in attesa per file.
Con una sorgente leggibile a blocchi e una dimensione nota, questa copia
può superare 1 GiB. Il limite di 1 GiB predefinito si applica ai percorsi
che preparano il file intero. L'ultimo blocco viene inviato dopo il salvataggio
del checkpoint. Le esportazioni Office vengono preparate prima dell'upload.

Il cruscotto distingue i dati in preparazione, quelli confermati dal
provider e i file in attesa del checkpoint. Per OneDrive mostra i MiB
confermati al secondo, in media sul tempo attivo della fase di copia
dall'ultimo avvio o ripresa. Il checkpoint
registra ogni elemento completato, anche quando i file finiscono fuori
ordine. I tempi di preparazione, copia e totale
si accumulano tra le riprese. Il worker misura il tempo attivo, comprese
le normali attese di I/O, ed esclude la pausa e l'attesa di una scelta
su un conflitto. Le letture simultanee contano una volta sola. Se il
worker rileva un intervallo di attività incerta, per esempio dopo uno
standby, lo esclude e lo segnala nel cruscotto.
Se più elementi nella stessa cartella sorgente hanno lo stesso nome, il
primo lo conserva e gli altri ricevono un progressivo, per esempio
`foto (1).jpg`, `foto (2).jpg` o `Album (1)`. Il progressivo evita i
nomi già occupati nella stessa cartella sorgente.

FSmove salva nell'inventario la data di creazione disponibile e cerca
di conservarla per i file copiati e le cartelle che crea. Per una voce
senza data, anche nelle copie già avviate, usa l'istante corrente. Se
il backend respinge il metadato o usa una data propria, la copia
prosegue con la data assegnata dalla destinazione. Su OneDrive il
timestamp originale è disponibile in `fileSystemInfo.createdDateTime`.
Il campo `driveItem.createdDateTime` indica la creazione nel servizio.

**Converti Google Apps** è attivo per impostazione predefinita, anche
per i checkpoint creati prima dell'aggiunta dell'opzione. Converte
Documenti, Fogli e Presentazioni Google in Word (`.docx`), Excel
(`.xlsx`) e PowerPoint (`.pptx`). FSmove conserva il nome e aggiunge
l'estensione Office se manca. Disattivando l'opzione, i file nativi
Google vengono saltati. La scelta si conserva con il checkpoint.

Quando la destinazione è OneDrive, FSmove sostituisce i caratteri
riservati, come `:`, con `_` nei nomi copiati. Applica la stessa regola
alle cartelle e usa un progressivo se due nomi della sorgente diventano
uguali. La ripresa applica la regola anche a un upload fallito con un
nome incompatibile.

Se un'esportazione non riesce o il tipo Google non ha un formato Office
supportato, FSmove salta quel file e registra il percorso, il formato
richiesto e il motivo disponibile. Usa **Scarica log della copia** per
ottenere il JSON del lavoro corrente. FSmove conserva un log separato
per ogni copia conclusa o interrotta sotto `/documenti/FSmove`.

Il cruscotto mostra una riga per ciascun contatore e una percentuale
accanto a **Cartelle**, **File** e **Dati**. I primi due valori indicano
gli elementi elaborati sul totale. La percentuale dei dati usa i byte
confermati sul volume noto da trasferire, con i file di dimensione ignota
indicati a parte.

Se un errore impedisce di copiare un file, un popup mostra l'operazione
fallita e i percorsi completi. **Salta file** registra il problema in
`copyErrors` nel log e prosegue con gli altri elementi. **Metti in pausa**
salva il checkpoint e conserva il file tra quelli da elaborare. Puoi usare
**Riprendi** dalla stessa finestra o riaprire FSmove in seguito.
I problemi di inventario o di salvataggio del checkpoint sospendono la copia.

Quando una cartella esiste già a destinazione, FSmove ne riusa il
contenuto come destinazione per i suoi figli. Per gli altri conflitti
puoi scegliere **Salta**, **Rinomina copia** o **Sovrascrivi**. La
sovrascrittura è disponibile per file con versione sui backend in
memoria e IndexedDB, che possono verificare la versione al salvataggio.
Se la sorgente cambia rispetto all'inventario, FSmove mostra il percorso
e i metadati che differiscono. Puoi saltare il file o sospendere la copia.

- **Pausa** o la chiusura della finestra scartano il trasferimento
  parziale e conservano il checkpoint. Riaprendo FSmove puoi scegliere
  **Continua copia** o **Interrompi copia**. Durante la preparazione, il
  checkpoint conserva ogni gruppo di cartelle completato e permette di
  ricostruire la coda. Durante la copia, conserva gli elementi completati.
- **Stop** e **Interrompi copia** aprono una richiesta di conferma. Dopo
  la conferma FSmove scarta il trasferimento parziale, cancella il database
  della copia e torna al setup. I file e le cartelle già completati restano
  disponibili. Se il salvataggio di un file è già in corso, viene
  atteso il suo esito prima della pulizia.

FSmove esegue inventario e copia in un Web Worker, anche con la scheda
in secondo piano. Il browser può sospendere o terminare il worker. Alla
riapertura della scheda si riprende il lavoro e il tempo registrato
all'ultimo checkpoint.
Per far avanzare una copia a browser chiuso o durante lo standby serve
un esecutore esterno, su un host che rimanga attivo.

FSmove apre un solo lavoro alla volta tra le schede della stessa origine.
Richiede l'accesso in lettura e scrittura alla radice `/` e un mount
scrivibile su `/documenti` per l'inventario. Il mount IndexedDB
predefinito conserva il database tra i lanci. Per riprendere dopo il
riavvio del servizio anche sorgente e destinazione devono essere ancora
disponibili. Il mount in memoria `/work` vive quanto il servizio VFS.

## Configurazione del VFS

Apri **Impostazioni → Servizio VFS**. All'avvio sono configurati `/work`
in memoria e `/documenti` su IndexedDB pubblico. Da qui puoi avviare o
arrestare il servizio, vedere i mount, aggiungerne uno o rimuoverlo. Per
un nuovo mount scegli un backend e un percorso assoluto come `/archivio`.
L'opzione **Sola lettura** vale per quel mount.

| Backend | Dato da fornire | Persistenza |
| --- | --- | --- |
| Memoria del worker | Il percorso VFS | I contenuti vivono fino all'arresto del worker. |
| IndexedDB pubblico | Nome database facoltativo | Stessa origine e partizione di storage. |
| IndexedDB privato | Nome database facoltativo | Namespace legato al tab. Il desktop usa Web Locks, dove disponibili, per separare schede aperte che ereditano lo stesso ID. |
| Cartella del PC | Cartella selezionata tramite il browser | I dati restano sul PC. Dopo il reload occorre selezionare di nuovo la cartella. |
| Google Drive o OneDrive | ID cartella facoltativo e login SSO | I dati vivono presso il provider. Senza ID si monta la radice dell'utente. |

Per limitare i terminali ed Esplora file a un sottoalbero, imposta
**Accesso delle applicazioni** prima di aprire la finestra. Per esempio,
con radice `/documenti`, il file del primo esempio si vede come
`/virtual/prova.txt` nel terminale e `/prova.txt` in Esplora file.
**Sola lettura** limita entrambe le applicazioni alla lettura.
Le modifiche all'accesso si applicano alle nuove connessioni. Per applicarle
a una finestra aperta, chiudila e riaprila.

Chiudere una finestra rilascia la sua connessione dati e il suo export.
Arrestare il servizio termina VFS Speed, chiude le applicazioni che usano
il VFS e interrompe l'accesso ai mount. Puoi riavviare il VFS dalle impostazioni o aprendo
un'applicazione che lo usa.
Uno smontaggio può fallire con `EBUSY` se un'operazione o un file aperto
usa il mount. La documentazione del servizio descrive la visibilità delle
scritture e il commit alla chiusura del file. [Gestione del servizio](../../docs/servizio-vfs.md#gestione-del-servizio)

Il desktop salva sfondo, mount configurati e accesso delle applicazioni nelle
preferenze della stessa origine. Salva il nome del database IndexedDB,
non i contenuti. Gli handle delle cartelle del PC durano nell'istanza
corrente del desktop.

## Google Drive e OneDrive

Modifica [sso.json](sso.json) con gli ID client OAuth pubblici. Verifica che il
deployment includa il file all'indirizzo `examples/desktop/sso.json`.
Per Google aggiungi l'origine esatta tra le **Origini JavaScript autorizzate**
del client OAuth per applicazioni web. Per esempio, per
`https://example.com/pacos/examples/desktop/index.html` registra
`https://example.com`. Per Microsoft configura una piattaforma
**Single-page application (SPA)** con questo redirect, oppure imposta
`microsoft.redirect_uri`:

```text
http://127.0.0.1:8766/dist/desktop/pyterm/auth/redirect.html
```

In **Impostazioni → Servizio VFS → Aggiungi un mount**, seleziona il
provider, indica un **Percorso VFS** come `/google` e, se serve, l'ID
della cartella. Con **Monta**, al primo accesso compare il dialogo PacOS.
Premi **Continua** per aprire il popup del provider. Il modulo
**Accesso delle applicazioni** imposta la radice e i permessi delle nuove
connessioni al VFS. Per un mount in sola lettura il desktop richiede
gli scope `drive.readonly` o `Files.Read`. Per la scrittura richiede
`drive` o `Files.ReadWrite`. Il login inizia durante l'aggiunta del mount.
Per un mount ripristinato dal browser può iniziare al primo accesso.

Il desktop riusa gli handler JavaScript di PyTerm nella pagina padre e
chiama `pyterm.sso.aaccess_token()` da un worker di autenticazione separato.
Anche `pyterm.sso` nel REPL usa la stessa sessione. Il provider può così
rispondere mentre il worker del terminale attende un'I/O del VFS. I token
vengono gestiti dal flusso SSO del provider e restano fuori dalle preferenze
del desktop. [Guida SSO di PyTerm](https://github.com/74m15/pyscript-python-terminal/blob/f6f6949e7665f4198a5aa9d9e8107b506afbd11e/doc/sso.md)

## Struttura dell'esempio

| File | Responsabilità |
| --- | --- |
| [index.html](index.html) | Menu, schermate delle applicazioni e dialoghi. |
| [desktop.css](desktop.css) | Aspetto del desktop, della barra e delle finestre. |
| [desktop.mjs](desktop.mjs) | Avvio del servizio, preferenze, mount, finestre e connessione con l'iframe. |
| [taskbar.mjs](taskbar.mjs) | Menu PacOS, orologio, pulsanti e azioni delle finestre, ripristino del focus. |
| [explorer.mjs](explorer.mjs) | Albero, viste, selezione, proprietà e anteprime. |
| [explorer-transfers.mjs](explorer-transfers.mjs) | Trasferimenti a blocchi e gestione ZIP con zip.js. |
| [speed-dashboard.mjs](speed-dashboard.mjs) | Controlli e cruscotti di VFS Speed. |
| [speed-benchmark.mjs](speed-benchmark.mjs) | Carichi di prova, misure e pulizia dei campioni nel VFS. |
| [fsmove-ui.mjs](fsmove-ui.mjs) | Selettori delle cartelle, cruscotto e azioni di FSmove. |
| [fsmove-worker.mjs](fsmove-worker.mjs) | Esecuzione di FSmove e comandi di pausa, ripresa e conflitto. |
| [fsmove-client.mjs](fsmove-client.mjs) | Collegamento tra il cruscotto e il worker. |
| [fsmove-clock.mjs](fsmove-clock.mjs) | Misura delle fasi attive e rilevamento degli intervalli incerti. |
| [fsmove.mjs](fsmove.mjs) | Inventario, checkpoint, copia a blocchi e gestione dei conflitti. |
| [vfs_speed.py](vfs_speed.py) | Benchmark VT100 di PyTerm sulla proiezione `/virtual`. |
| [terminal-bridge.mjs](terminal-bridge.mjs) | Richiede al desktop una porta dati e una porta SSO quando PyTerm avvia o riavvia Python. |
| [auth.mjs](auth.mjs) e [auth-worker.mjs](auth-worker.mjs) | Sessione OAuth della pagina e accesso ai token da `pyterm.sso`. |
| [prepare.py](prepare.py) | Prepara PyTerm, Mandelbrot Explorer e gli asset di terze parti. |

Il padre convalida l'origine e la finestra che richiede la connessione.
L'iframe riceve solo le porte del proprio export e del servizio SSO. La
porta di amministrazione resta nella pagina padre. [Estendere il desktop](estensione.md)

## Risoluzione dei problemi

| Sintomo | Verifica |
| --- | --- |
| Il desktop chiede di preparare gli asset | Esegui `python -m examples.desktop.prepare` prima di caricare la pagina. |
| La risposta della wheel è HTML o il download risponde 404 | Controlla il percorso indicato nel messaggio. Servi `dist/` come file statici dalla radice del repository e, se presente, verifica il parametro `?wheel=`. Un server con fallback verso `index.html` deve escludere i percorsi degli asset. |
| La wheel è corrotta | Riesegui `python -m examples.desktop.prepare` e ricarica la pagina. Per una wheel personalizzata ricostruisci e sostituisci il file servito. |
| L'indicatore rimane su avvio o il terminale segnala un errore di inizializzazione | Controlla che il server parta dalla radice del repository e che wheel, runtime e worker siano raggiungibili. |
| Il terminale segnala che l'I/O proiettato richiede JSPI | Usa un browser compatibile o il profilo isolato con un worker che possa usare memoria condivisa. |
| Un URL di sfondo non si carica | Verifica che restituisca un'immagine HTTP(S) raggiungibile dal browser. Se usi il profilo isolato, verifica anche le policy della risorsa. |
| Il selettore della cartella PC non si apre | Usa un browser che esponga `showDirectoryPicker()` su localhost o HTTPS. |
| Google o Microsoft risultano non configurati | Controlla il relativo `client_id` in `examples/desktop/sso.json`. |
| Nessun dialogo di accesso dopo **Monta** | Leggi il messaggio sotto il pulsante. Per Google, il browser deve raggiungere `https://accounts.google.com/gsi/client` per caricare il login. |
| Il provider rifiuta il popup o il redirect | Controlla origine, URI registrata, autorizzazione ai popup e profilo d'isolamento. |
| Il terminale vede ancora la radice precedente | Apri una nuova finestra per ottenere un nuovo export. |
