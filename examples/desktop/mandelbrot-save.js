// Included in the prepared Mandelbrot module, which supplies the image encoder.
let savingPNG = false;

async function exportPNG(pickLocation) {
  if (savingPNG) return;
  savingPNG = true;
  const name = fileName();
  try {
    let destination;
    if (pickLocation && window.showSaveFilePicker) {
      try {
        destination = await window.showSaveFilePicker({
          suggestedName: name,
          startIn: "pictures",
          types: [{description: "PNG image", accept: {"image/png": [".png"]}}],
        });
      } catch (error) {
        if (error.name === "AbortError") return;
        if (error.name !== "SecurityError") throw error;
      }
    }

    const blob = await imageBlob();
    if (destination) {
      const stream = await destination.createWritable();
      try {
        await stream.write(blob);
        await stream.close();
      } catch (error) {
        await stream.abort().catch(() => {});
        throw error;
      }
      toast("circle-check", "Image saved");
    } else {
      const url = URL.createObjectURL(blob);
      const link = Object.assign(document.createElement("a"), {href: url, download: name});
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
      toast("download", "Download started");
    }
  } catch (error) {
    toast("circle-alert", "Could not save: " + error.message, 4000);
  } finally {
    savingPNG = false;
  }
}

$("btnSave").onclick = $("btnQuickSave").onclick = () => exportPNG(true);
$("btnDownload").onclick = () => exportPNG(false);
if (!window.showSaveFilePicker) {
  $("btnSave").remove();
  $("btnQuickSave").title = "Download PNG";
}
