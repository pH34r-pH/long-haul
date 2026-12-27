/* global mermaid */
// Called by the app with untrusted diagram source. The title carries the result back.
async function draw(source, dark, fit) {
  try {
    mermaid.initialize({ startOnLoad: false, securityLevel: 'strict', suppressErrorRendering: true, theme: dark ? 'dark' : 'default' });
    const { svg } = await mermaid.render('diagram', source);
    const host = document.getElementById('host');
    host.innerHTML = svg;
    // In the transcript a tall diagram shrinks to fit its card; full screen (fit 0) shows it at natural size.
    if (fit) host.querySelector('svg').style.maxHeight = `${fit - 16}px`;
    document.title = `height:${Math.ceil(host.getBoundingClientRect().height)}`;
  } catch (error) {
    console.warn(error);
    document.title = 'failed';
  }
}
window.draw = draw;
