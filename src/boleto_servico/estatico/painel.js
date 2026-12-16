document.addEventListener("click", async (e) => {
  const botao = e.target.closest("[data-copiar]");
  if (!botao) return;
  const texto = botao.dataset.copiar;
  let copiou = true;
  try {
    await navigator.clipboard.writeText(texto);
  } catch { // endereço sem HTTPS não tem a API de área de transferência
    const campo = document.createElement("textarea");
    campo.value = texto;
    document.body.append(campo);
    campo.select();
    copiou = document.execCommand("copy");
    campo.remove();
  }
  const rotulo = botao.querySelector("span");
  const antes = rotulo.dataset.antes ??= rotulo.textContent;
  rotulo.textContent = copiou ? "Copiado" : "Não foi possível copiar";
  setTimeout(() => (rotulo.textContent = antes), 2500);
});

// Arquivo: o input cobre a área, então soltar funciona sem código; aqui só o retorno visual.
const arquivo = document.querySelector(".solte input");
if (arquivo) {
  const area = arquivo.closest(".solte");
  const mostrar = () => {
    if (arquivo.files[0]) area.querySelector("[data-arquivo]").textContent = arquivo.files[0].name;
    area.classList.toggle("cheio", !!arquivo.files[0]);
  };
  arquivo.addEventListener("change", mostrar);
  for (const tipo of ["dragenter", "dragover"]) area.addEventListener(tipo, () => area.classList.add("sobre"));
  for (const tipo of ["dragleave", "drop"]) area.addEventListener(tipo, () => area.classList.remove("sobre"));
  mostrar();
}

// Evita envio duplicado por clique duplo
document.addEventListener("submit", (e) => {
  if (e.target.dataset.enviado) e.preventDefault();
  e.target.dataset.enviado = "1";
});
window.addEventListener("pageshow", () => document.querySelectorAll("form").forEach((f) => delete f.dataset.enviado));

// Vários arquivos: mostra a quantidade e avisa que os dados esperados não se aplicam.
arquivo?.addEventListener("change", () => {
  const n = arquivo.files.length;
  if (n > 1) document.querySelector("[data-arquivo]").textContent = `${n} arquivos escolhidos`;
  const aviso = document.querySelector("[data-lote]");
  if (aviso) aviso.hidden = n < 2;
});

// Assistente: sem este código, o formulário abre a resposta numa página própria.
for (const f of document.querySelectorAll("[data-conversa]")) f.addEventListener("submit", async (e) => {
  e.preventDefault();
  e.stopImmediatePropagation();
  const form = e.currentTarget, area = form.parentElement, falas = area.parentElement.querySelector("[data-falas]");
  if (area.dataset.ocupado) return;
  const dados = new FormData(form, e.submitter);
  const campo = form.querySelector("[name=pergunta]");
  area.dataset.ocupado = "1";
  if (!falas.querySelector(".fala")) falas.replaceChildren();
  const espera = area.parentElement.querySelector("[data-espera]").content.firstElementChild.cloneNode(true);
  const pensando = espera.querySelector(".pensando");
  espera.querySelector(".feita").textContent = dados.get("atalho") ? e.submitter.textContent : dados.get("pergunta");
  falas.append(espera);
  espera.scrollIntoView({ block: "end" });
  if (campo) campo.value = "";
  try {
    const r = await fetch(form.action, { method: "POST", body: new URLSearchParams(dados), headers: { "X-Trecho": "1" } });
    if (r.redirected) return location.reload(); // sessão encerrada
    if (!r.ok) throw new Error(r.status);
    const modelo = document.createElement("template");
    modelo.innerHTML = await r.text(); // montado e escapado pelo servidor
    const resposta = modelo.content.firstElementChild;
    espera.replaceWith(resposta);
    resposta.scrollIntoView({ block: "start" });
  } catch {
    pensando.className = "";
    pensando.textContent = "Não consegui responder. Tente de novo.";
  } finally {
    delete area.dataset.ocupado;
    campo?.focus();
  }
});

// A tela acompanha sozinha: pergunta se algo mudou e, se mudou, troca só o conteúdo.
let pulso = document.body.dataset.pulso, editou = false, conferindo = false;
const principal = document.querySelector("main[data-vivo]");
const CAMPOS = "input,textarea,select";
for (const tipo of ["input", "change"]) principal?.addEventListener(tipo, () => (editou = true));

// O que a tela mostra, sem o que muda a cada abertura. Novidade em outro boleto não interrompe ninguém.
function retratar(main) {
  const copia = main.cloneNode(true);
  for (const e of copia.querySelectorAll(".vistos, .aviso")) e.remove();
  return copia.innerHTML;
}
let retrato = principal && retratar(principal);

// Tempo do passo em curso: contado aqui, para a tela nunca parecer parada.
let aberta = Date.now();
function contarTempo() {
  for (const e of principal?.querySelectorAll("[data-ha]") ?? []) {
    const s = +e.dataset.ha + Math.round((Date.now() - aberta) / 1000);
    e.textContent = s < 60 ? `há ${s} s` : `há ${Math.floor(s / 60)} min ${s % 60} s`;
    const demora = principal.querySelector("[data-demora]");
    if (demora) demora.hidden = s < 200;
  }
}
contarTempo();
setInterval(contarTempo, 1000);

function ocupada() { // trocar agora apagaria o que a pessoa está fazendo
  return editou || document.activeElement?.matches(`main :is(${CAMPOS})`)
    || principal.querySelector("details[open]:not(.passo), [popover]:popover-open, :active")
    || principal.contains(getSelection().focusNode) && !getSelection().isCollapsed;
}

function trocar(nova) {
  const chegou = nova.querySelector("main");
  // A imagem já aberta continua: baixar de novo contaria como outra visualização do documento.
  for (const img of chegou.querySelectorAll(".original img")) {
    const atual = [...principal.querySelectorAll(".original img")].find((a) => a.getAttribute("src") === img.getAttribute("src"));
    if (atual) img.replaceWith(atual);
  }
  const y = scrollY, x = principal.querySelector(".colunas")?.scrollLeft;
  const foco = principal.contains(document.activeElement) && document.activeElement.getAttribute("href");
  principal.replaceChildren(...chegou.childNodes);
  aberta = Date.now();
  contarTempo();
  if (x) principal.querySelector(".colunas")?.scrollTo(x, 0);
  if (foco) [...principal.querySelectorAll("a")].find((a) => a.getAttribute("href") === foco)?.focus({ preventScroll: true });
  scrollTo(scrollX, y);
  document.title = nova.title;
}

function avisarNovidade() {
  if (document.querySelector(".novidade")) return;
  const botao = document.createElement("button");
  botao.type = "button";
  botao.className = "botao primario novidade";
  botao.textContent = "Há novidades. Atualizar a tela";
  botao.addEventListener("click", () => location.reload());
  document.body.append(botao);
}

async function acompanhar() {
  if (document.hidden || conferindo) return;
  conferindo = true;
  try {
    const r = await fetch("/painel/pulso", { cache: "no-store" });
    if (r.redirected) return location.reload(); // sessão encerrada
    const agora = r.ok && await r.text();
    if (!agora || agora === pulso) return;
    const url = new URL(location.href);
    url.searchParams.delete("ok"); // o aviso da ação anterior já foi lido
    const p = await fetch(url, { cache: "no-store" });
    if (!p.ok || p.redirected) return;
    const nova = new DOMParser().parseFromString(await p.text(), "text/html");
    const menu = document.querySelector(".lateral nav");
    if (!menu.contains(document.activeElement)) menu.replaceChildren(...nova.querySelector(".lateral nav").childNodes);
    const novo = principal && retratar(nova.querySelector("main"));
    if (principal && novo !== retrato) {
      retrato = novo;
      if (ocupada()) avisarNovidade();
      else {
        trocar(nova);
        document.querySelector(".novidade")?.remove();
      }
    }
    pulso = nova.body.dataset.pulso;
  } catch { // servidor reiniciando ou sem rede: tenta na próxima
  } finally {
    conferindo = false;
  }
}
if (pulso) {
  // Com um boleto sendo lido na tela, pergunta mais vezes para mostrar cada passo.
  const repetir = async () => {
    await acompanhar();
    setTimeout(repetir, principal?.querySelector("[data-lendo]") ? 1000 : 3000);
  };
  setTimeout(repetir, 1000);
  document.addEventListener("visibilitychange", acompanhar);
}

// Menu recolhido: só ícones. A escolha fica num cookie, que o servidor lê ao montar a próxima tela.
document.querySelector("[data-recolher]")?.addEventListener("click", (e) => {
  const recolhido = document.body.classList.toggle("recolhido"), botao = e.currentTarget;
  document.cookie = `menu=${recolhido ? "recolhido" : ""}; path=/painel; max-age=${recolhido ? 31536000 : 0}; samesite=strict`;
  botao.setAttribute("aria-expanded", !recolhido);
  botao.title = recolhido ? "Expandir menu" : "Recolher menu";
  for (const a of document.querySelectorAll(".lateral nav a")) {
    if (recolhido) a.title = a.querySelector("span").textContent;
    else a.removeAttribute("title");
  }
});
