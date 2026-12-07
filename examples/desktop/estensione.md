# Estendere il desktop pacfs

Il **menu PacOS** avvia le applicazioni del desktop. Un **programma
PyTerm** è uno script Python eseguito dentro una finestra del terminale.
Puoi pubblicarlo nel catalogo PyTerm, aprirlo direttamente dal menu PacOS
o creare una finestra per un'applicazione web.

I passaggi seguenti si applicano ai sorgenti in `examples/desktop/`.
I file generati in `dist/desktop/` vengono ricreati da
`python -m examples.desktop.prepare`. [Avviare il desktop](README.md#preparazione-e-avvio)

## 1. Creare un programma Python con accesso al VFS

Crea `examples/desktop/programmi/note.py`. Questo programma usa
`pyterm.App` per il prompt e `pathlib` per scrivere nel mount IndexedDB
predefinito. Il comando `salva` crea o sostituisce la nota, mentre
`leggi` la mostra.

```python
from pathlib import Path

import pyterm

note = Path("/virtual/documenti/nota.txt")
app = pyterm.App("note", intro="Usa salva, leggi ed exit.")


@app.command
def salva(*parole):
    "Salva il testo nella nota."
    if not parole:
        return "Uso: salva TESTO"
    try:
        note.write_text(" ".join(parole), encoding="utf-8")
    except OSError as error:
        return f"Impossibile salvare la nota: {error}"
    return "Nota salvata."


@app.command
def leggi():
    "Mostra il testo della nota."
    try:
        return note.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "La nota non esiste ancora."


app.run()
```

L'esempio presume che il terminale esponga la radice della foresta. Se
l'export ha radice `/documenti`, usa `/virtual/nota.txt`. Con un export
in sola lettura, `leggi` funziona per i file esistenti e `salva` riporta
il rifiuto della scrittura.

## 2. Pubblicare il programma nel catalogo PyTerm

Crea `examples/desktop/programmi/index.json` accanto a `note.py`:

```json
{
  "programs": [
    {
      "id": "note",
      "file": "note.py",
      "title": "Note VFS",
      "description": "Legge e salva una nota nel VFS del desktop.",
      "onexit": "continue"
    }
  ]
}
```

Usa un `id` univoco. `file` è relativo alla directory dell'indice.
`requires` può indicare i pacchetti PyPI da installare prima
dell'esecuzione, purché compatibili con Pyodide. Per esempio,
`"requires": ["pyfiglet"]`. Le librerie Python contenute nel catalogo si
dichiarano con `libraries` nell'indice e `uses` nel programma.
`"onexit": "continue"` riporta al REPL. `"onexit": "stop"` arresta Python
e lascia disponibile il riavvio. [Riferimento ai cataloghi PyTerm](https://github.com/74m15/pyscript-python-terminal/blob/f6f6949e7665f4198a5aa9d9e8107b506afbd11e/doc/custom-programs.md#adding-a-program-to-the-programs-menu)

Nel terminale apri **Programs → Load programs from URL…** e inserisci
`http://127.0.0.1:8766/examples/desktop/programmi/index.json`. Poi scegli
**Note VFS** dal menu o esegui `run("note")`. Puoi anche caricare il catalogo
dal prompt:

```python
from pyterm import programs

programs.load("http://127.0.0.1:8766/examples/desktop/programmi/index.json")
run("note")
```

Caricare un catalogo seleziona quell'elenco al posto del catalogo corrente.
Per mantenere più programmi nello stesso menu, aggiungili allo stesso
`index.json`. PyTerm supporta anche `run("/virtual/documenti/script.py")`
per uno script già presente nel VFS, senza passare dal catalogo.

Prova `salva acquista il pane`, poi `leggi` e `exit`. Chiudi e riapri
la finestra, ricarica il catalogo e verifica che la nota sia ancora
leggibile da IndexedDB. Un catalogo caricato da un'altra origine richiede
CORS e PyTerm può chiedere conferma prima di avviarne automaticamente un
programma.

## 3. Avviare Note VFS dal menu PacOS

In [index.html](index.html), aggiungi al menu `pacos-menu` un pulsante
con il nome dell'applicazione e un'icona decorativa.

```html
<button id="open-notes" type="button">
  <span class="app-icon" aria-hidden="true">N</span>
  Note VFS
</button>
```

Nel ramo finale di [desktop.mjs](desktop.mjs), accanto alle chiamate
`taskbar.bindLauncher()`, registra il pulsante:

```javascript
const notes = document.querySelector("#open-notes");
taskbar.bindLauncher(notes, () => terminal({
  catalog: new URL("./programmi/index.json", import.meta.url).href,
  program: "note",
  title: "Note VFS",
}));
```

`terminal()` apre una finestra PyTerm e le consegna l'export VFS.
`catalog` indica l'elenco dei programmi e `program` indica la voce da
avviare. PyTerm mostra il prompt `note>` collegato a `/virtual`.

## 4. Aprire una finestra indipendente

Aggiungi al menu una voce con ID `open-about`, usando la stessa struttura
per icona e nome. In `desktop.mjs` usa
`taskbar.open()` per ottenere una finestra WinBox con pulsante sulla
barra e menu contestuale. Usa `focus` per scegliere il controllo da
attivare e `onclose` per rilasciare le risorse dell'applicazione.

```javascript
let aboutWindow;

function openAbout() {
  if (aboutWindow) {
    if (aboutWindow.min) aboutWindow.restore();
    aboutWindow.focus();
    aboutWindow.body.querySelector("section").focus();
    return;
  }
  const panel = document.createElement("section");
  panel.className = "settings";
  panel.tabIndex = -1;
  const text = document.createElement("p");
  text.textContent = "Questo desktop usa pacfs per condividere i file.";
  panel.append(text);

  aboutWindow = taskbar.open(windowOptions("Informazioni", panel, 420, 230), {
    focus() { panel.focus(); },
    onclose() { aboutWindow = null; },
  });
  panel.focus();
}
```

Nel ramo di inizializzazione registra la nuova voce:

```javascript
taskbar.bindLauncher(document.querySelector("#open-about"), openAbout);
```

Per una pagina web usa un iframe con un `title` descrittivo e passalo come
nodo a `windowOptions()`. Mantieni una variabile e una callback di
chiusura separate per ogni applicazione.

### Connettere una nuova app al VFS

Per un'app che deve accedere ai file, il desktop crea un export con una
radice e permessi minimi, quindi ottiene una nuova porta con
`admin.connect(nomeExport)`. Invia la porta dati all'iframe tramite
`postMessage` con origine esatta, dopo aver verificato origine e
`contentWindow` del mittente. Nella pagina o nel suo worker usa `Peer`
per l'I/O asincrono oppure proietta la porta in Pyodide dalla stessa
origine con `mountProjection()`. Alla chiusura chiama
`admin.disconnect(connection.id)` e revoca l'export se è dedicato
all'app. La porta amministrativa rimane nella pagina padre.
[Configurare gli export e i worker client](../../docs/servizio-vfs.md#creare-e-consegnare-un-export)

Il desktop registra ogni terminale per `contentWindow`. Il listener
seleziona la finestra dal mittente, verifica l'origine e associa l'export
alla sessione di quella finestra. [Bridge di PyTerm](terminal-bridge.mjs)
