#!/usr/bin/env python3
"""Liga o ?tv=1 (abrir direto no modo TV) no Painel das OLTs que está no servidor,
sem trocar o resto do arquivo.

Uso:  sudo python3 aplicar-tv-url.py [/var/www/painel-olt/index.html]

- Faz backup (index.html.antes-tv-<data>) antes de mexer.
- Só acrescenta um <script> antes do </body>; não altera o código do painel.
- Rodar de novo não duplica nada.
"""
import shutil, sys, time

ARQ = sys.argv[1] if len(sys.argv) > 1 else "/var/www/painel-olt/index.html"
MARCA = "<!-- modo-tv-url -->"

SNIPPET = MARCA + r"""
<script>
/* ?tv=1 abre direto no modo TV; a URL acompanha o modo TV (ligar põe ?tv=1, sair tira). */
(function(){
  var btn = document.getElementById('btnTv');
  if (!btn) return;
  var on = function(){ return document.body.classList.contains('tv-on'); };
  var sync = function(){
    try {
      var u = new URL(location.href);
      if (on()) u.searchParams.set('tv', '1'); else u.searchParams.delete('tv');
      if (u.href !== location.href) history.replaceState(history.state, '', u.href);
    } catch(e){}
  };
  new MutationObserver(sync).observe(document.body, { attributes:true, attributeFilter:['class'] });
  /* aberto pela URL o navegador recusa tela cheia sem gesto: tenta no primeiro toque/tecla */
  var retry = function(){
    var d = document.documentElement;
    if (on() && !document.fullscreenElement && d.requestFullscreen) d.requestFullscreen().catch(function(){});
  };
  var go = function(){
    try {
      var tv = new URLSearchParams(location.search).get('tv');
      if (tv === null || /^(0|false|nao|não)$/i.test(tv) || on()) return;
      btn.click();
      document.addEventListener('pointerdown', retry, { once:true });
      document.addEventListener('keydown', retry, { once:true });
    } catch(e){}
  };
  if (document.readyState === 'complete') setTimeout(go, 300);
  else window.addEventListener('load', function(){ setTimeout(go, 300); });
})();
</script>
"""

def main():
    try:
        html = open(ARQ, encoding="utf-8").read()
    except OSError as e:
        sys.exit(f"Não consegui ler {ARQ}: {e}")
    if MARCA in html:
        print(f"Já aplicado em {ARQ}. Nada a fazer.")
        return
    if "searchParams.set('tv'" in html:
        print(f"{ARQ} já tem o ?tv=1 embutido. Nada a fazer.")
        return
    if 'id="btnTv"' not in html:
        sys.exit(f"{ARQ} não tem o botão do modo TV (id=\"btnTv\"). Nada foi alterado.")
    i = html.lower().rfind("</body>")
    if i < 0:
        sys.exit(f"{ARQ} não tem </body>. Nada foi alterado.")
    bak = f"{ARQ}.antes-tv-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(ARQ, bak)
    open(ARQ, "w", encoding="utf-8").write(html[:i] + SNIPPET + html[i:])
    print(f"Pronto: ?tv=1 ligado em {ARQ}")
    print(f"Backup: {bak}  (para desfazer: sudo cp '{bak}' '{ARQ}')")

if __name__ == "__main__":
    main()
