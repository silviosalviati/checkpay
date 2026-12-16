"""Assistente: pergunta em português -> consulta de leitura -> resposta com os dados do sistema.

A IA só traduz a pergunta num `Pedido`. Quem busca e soma é o código, então os valores são
sempre os do sistema. Texto livre da IA só aparece nas dúvidas sobre regras, e é descartado se
trouxer um número que não estava na fonte. Nada aqui grava, aprova ou paga.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import Connection

from . import antifraude as af
from . import aprendizado as ap
from . import contas_a_pagar as cp
from . import ia, veredito
from .config import Config
from .lgpd import mascarar_texto

PERGUNTA_MAXIMA = 300
MOSTRAR = 8
_vez = threading.Semaphore(2)  # cada resposta ocupa a CPU: o excesso é recusado na hora

Situacao = Literal["todos", "aprovar", "pagar", "pagos", "rejeitados", "problema", "suspeitos"]
Periodo = Literal["todos", "hoje", "vencidos", "amanha", "semana", "mes", "mes_passado", "proximo_mes", "ano"]


class Pedido(BaseModel):
    """Sem valores padrão no que a IA preenche: com eles, o formato deixaria os campos opcionais."""
    acao: Literal["listar", "somar", "previsao", "gastos", "fornecedor", "este_boleto", "explicar", "fora"]
    situacao: Situacao
    periodo: Periodo
    fornecedor: str = Field(max_length=60)
    categoria: str = Field(json_schema_extra={"enum": ["", *ap.CATEGORIAS]})
    acima_de: float = Field(ge=0)


def pedido(acao: str, situacao: str = "todos", periodo: str = "todos") -> Pedido:
    return Pedido(acao=acao, situacao=situacao, periodo=periodo, fornecedor="", categoria="", acima_de=0)


ROTEIRO = """Você transforma a pergunta do usuário de um sistema de contas a pagar em um pedido JSON. Não responda a pergunta.
acao: listar (ver, mostrar, quais, tem), somar (quanto, total, quantos), previsao (quanto vou precisar no futuro, que contas ainda vão chegar), gastos (em que se gasta mais, gasto por categoria), fornecedor (tudo sobre um fornecedor), este_boleto (pergunta sobre o boleto aberto na tela: posso pagar, por que este é suspeito), explicar (dúvida sobre regra, fraude ou como usar o sistema), fora (assunto sem relação com contas e boletos).
situacao: todos, aprovar (esperam decisão), pagar (já aprovados, falta pagar), pagos (já pagos), rejeitados, problema (bloqueados ou ilegíveis), suspeitos (golpe, fraude, falso).
periodo: todos, hoje, vencidos, amanha, semana (próximos 7 dias), mes (este mês), mes_passado, proximo_mes, ano.
fornecedor: nome da empresa citada, ou vazio. categoria: só se a pergunta citar o tipo de gasto, ou vazio. acima_de: valor mínimo em reais, ou 0.
Exemplos:
o que vence hoje? {"acao":"listar","situacao":"todos","periodo":"hoje","fornecedor":"","categoria":"","acima_de":0}
quanto já paguei pra Vivo esse mês {"acao":"somar","situacao":"pagos","periodo":"mes","fornecedor":"Vivo","categoria":"","acima_de":0}
quantos boletos para aprovar acima de 2 mil {"acao":"somar","situacao":"aprovar","periodo":"todos","fornecedor":"","categoria":"","acima_de":2000}
tem algum golpe na fila? {"acao":"listar","situacao":"suspeitos","periodo":"todos","fornecedor":"","categoria":"","acima_de":0}
quanto foi de aluguel no mês passado {"acao":"somar","situacao":"todos","periodo":"mes_passado","fornecedor":"","categoria":"Aluguel e condomínio","acima_de":0}
que contas do mês ainda vão chegar? {"acao":"previsao","situacao":"todos","periodo":"mes","fornecedor":"","categoria":"","acima_de":0}
quanto deu de seguro este ano {"acao":"somar","situacao":"todos","periodo":"ano","fornecedor":"","categoria":"Seguros","acima_de":0}
posso pagar esse? {"acao":"este_boleto","situacao":"todos","periodo":"todos","fornecedor":"","categoria":"","acima_de":0}
por que precisa de dois aprovadores? {"acao":"explicar","situacao":"todos","periodo":"todos","fornecedor":"","categoria":"","acima_de":0}"""

AJUDA = """Você ajuda quem paga contas numa empresa. Responda em português simples, em no máximo 3 frases curtas, sem listas. Use só o que está abaixo. Se a resposta não estiver aqui, diga que não sabe e que a pessoa deve perguntar ao administrador. Nunca diga que é seguro pagar: quem decide é o sistema e as pessoas.

Como o sistema funciona:
- Um lançador envia o boleto. O sistema lê, confere os dígitos, o valor, o vencimento e a conta que recebe. Um aprovador aprova ou rejeita. Depois, um lançador paga no banco e registra aqui. O sistema não movimenta dinheiro.
- Quem enviou não aprova, e quem aprovou não paga.
- Falso ou adulterado: o código não bate com o que está impresso, a conta está bloqueada ou o banco mostrou outro nome. Não pague e avise o fornecedor por um telefone que você já tinha.
- Suspeito: algo foge do normal, como conta diferente da habitual, valor muito alto ou PDF editado. Confirme com o fornecedor antes de aprovar.
- Ainda não confirmado: o código está certo, mas a conta nunca foi confirmada. O lançador cadastra a conta com os dados do contrato e um aprovador confirma.
- Parece verdadeiro: o código confere e a conta já foi confirmada. Verdadeiro: além disso, o banco mostrou o nome do fornecedor.
- Antes de pagar, o lançador digita o CPF ou CNPJ e o valor que o banco mostrou. Se o banco mostrar outro beneficiário, a aprovação é cancelada na hora: não pague.
- Dois aprovadores são exigidos quando o valor é alto, a conta foi confirmada há pouco tempo ou há alerta de fraude.
- Golpes comuns: boleto com a conta trocada, aviso de mudança de banco por e-mail, pedido de Pix com urgência, nome de fornecedor com outro CNPJ. Nunca use o telefone impresso no boleto suspeito.
- Para bloquear uma conta golpista, o aprovador abre o boleto, clica na conta que recebe e usa Bloquear conta.
- A inteligência artificial roda neste computador e não envia boletos para fora. Ela sugere a categoria e aponta alertas, mas não aprova nem paga. Corrigir a categoria de um boleto ensina o sistema para os próximos.
- Relatórios mostram gastos por mês e categoria, e exportam para o Excel."""


@dataclass
class Resposta:
    texto: str
    entendi: str = ""
    itens: list[cp.Item] = field(default_factory=list)
    linhas: list[tuple[str, Decimal]] = field(default_factory=list)
    esperados: list[ap.Esperado] = field(default_factory=list)
    link: tuple[str, str] | None = None
    da_ia: bool = False     # texto escrito pela IA


# Perguntas prontas: resposta imediata, sem passar pela IA.
ATALHOS: dict[str, tuple[str, Pedido]] = {
    "boleto": ("O que devo fazer com este boleto?", pedido("este_boleto")),
    "hoje": ("O que vence hoje?", pedido("listar", periodo="hoje")),
    "semana": ("Quanto vence nos próximos 7 dias?", pedido("somar", periodo="semana")),
    "golpes": ("Há boletos suspeitos?", pedido("listar", "suspeitos")),
    "previsao": ("Quanto vou precisar no mês que vem?", pedido("previsao", periodo="proximo_mes")),
    "gastos": ("Onde estamos gastando mais?", pedido("gastos", periodo="ano")),
}

NOMES_SITUACAO = {"todos": "", "aprovar": "aguardando aprovação", "pagar": "aprovados, a pagar", "pagos": "pagos",
                  "rejeitados": "rejeitados", "problema": "com problema", "suspeitos": "com alerta de fraude"}
NOMES_PERIODO = {"todos": "", "hoje": "hoje", "vencidos": "vencidos", "amanha": "amanhã", "semana": "próximos 7 dias",
                 "mes": "este mês", "mes_passado": "mês passado", "proximo_mes": "mês que vem", "ano": "este ano"}
ABA = {"aprovar": "decidir", "pagar": "pagar", "problema": "problema", "pagos": "historico", "rejeitados": "historico"}


def intervalo(periodo: str, hoje: date) -> tuple[date, date] | None:
    inicio, um = hoje.replace(day=1), timedelta(days=1)
    seguinte = (inicio + timedelta(days=32)).replace(day=1)
    return {
        "hoje": (hoje, hoje), "amanha": (hoje + um, hoje + um), "semana": (hoje, hoje + timedelta(days=7)),
        "vencidos": (date.min, hoje - um), "mes": (inicio, seguinte - um),
        "mes_passado": ((inicio - um).replace(day=1), inicio - um),
        "proximo_mes": (seguinte, (seguinte + timedelta(days=32)).replace(day=1) - um),
        "ano": (date(hoje.year, 1, 1), date(hoje.year, 12, 31)),
    }.get(periodo)


def _aberto(i: cp.Item) -> bool:
    return i.situacao in ("AGUARDANDO", "APROVADO") and i.status in cp.PAGAVEIS


def _data_de(i: cp.Item, situacao: str, cfg: Config) -> date | None:
    quando = {"pagos": i.doc.pago_em, "rejeitados": i.doc.decidido_em}.get(situacao)
    return cfg.dia(quando) if quando else i.vencimento


def suspeito(c: Connection, cfg: Config, i: cp.Item) -> bool:
    return _aberto(i) and any(s.nivel == "ALTO" for s in af.sinais(c, cfg, i))


def selecionar(c: Connection, cfg: Config, p: Pedido, itens: list[cp.Item], nome: str | None) -> list[cp.Item]:
    regras, faixa = ap.ensinadas(itens), intervalo(p.periodo, cfg.hoje())
    filtro = {
        "aprovar": cp.ABAS["decidir"], "pagar": cp.ABAS["pagar"], "problema": cp.ABAS["problema"],
        "pagos": lambda i: i.situacao == "PAGO", "rejeitados": lambda i: i.situacao == "REJEITADO",
        "suspeitos": lambda i: suspeito(c, cfg, i),
        "todos": _aberto if p.periodo in ("hoje", "vencidos", "amanha", "semana") else
                 lambda i: i.status in cp.PAGAVEIS and i.situacao != "REJEITADO",
    }[p.situacao]
    out = []
    for i in itens:
        if nome and i.emissor != nome or p.acima_de and (i.valor or 0) < Decimal(str(p.acima_de)):
            continue
        if p.categoria and ap.categoria(i, regras)[0] != p.categoria:
            continue
        if faixa and not ((d := _data_de(i, p.situacao, cfg)) and faixa[0] <= d <= faixa[1]):
            continue
        if filtro(i):
            out.append(i)
    return sorted(out, key=lambda i: i.vencimento or date.max)


def achar_fornecedor(nome: str, itens: list[cp.Item]) -> str | None:
    alvo = af.sem_acento(nome).strip()
    nomes = list(dict.fromkeys(i.emissor for i in reversed(itens)))
    return next((n for n in nomes if alvo and alvo in af.sem_acento(n)), None) or next(
        (n for n in nomes if af.nomes_iguais(n, nome)), None)


def _quantos(n: int) -> str:
    return f"{n} boleto" + ("s" if n != 1 else "")


def executar(c: Connection, cfg: Config, p: Pedido, brl) -> Resposta:
    """Consultas. Só leitura, e os números saem daqui, nunca da IA."""
    itens, nome = cp.todos(c), None
    if p.fornecedor and not (nome := achar_fornecedor(p.fornecedor, itens)):
        return Resposta(f"Não encontrei nenhum boleto de “{p.fornecedor}”.", link=("Ver fornecedores", "/painel/fornecedores"))
    if p.acao == "previsao":
        return _previsao(cfg, p, itens, brl)
    if p.acao == "gastos":
        return _gastos(c, cfg, p, itens, nome, brl)

    partes = [nome, NOMES_SITUACAO[p.situacao], NOMES_PERIODO[p.periodo], p.categoria,
              f"a partir de {brl(Decimal(str(p.acima_de)))}" if p.acima_de else ""]
    entendi = "Boletos: " + (", ".join(x for x in partes if x) or "todos")
    achados = selecionar(c, cfg, p, itens, nome)
    n, total = len(achados), cp.somar(achados)
    link = ("Abrir lista", f"/painel?aba={ABA[p.situacao]}") if p.situacao in ABA else (
        ("Ver segurança", "/painel/seguranca") if p.situacao == "suspeitos" else None)
    if not n:
        texto = "Nenhum boleto suspeito em aberto." if p.situacao == "suspeitos" else "Nenhum boleto encontrado com esse filtro."
    elif p.acao == "fornecedor" and nome:
        pago = cp.somar(i for i in achados if i.situacao == "PAGO")
        texto = f"{nome}: {_quantos(n)}, somando {brl(total)}. Já foram pagos {brl(pago)}."
        fid = next((i.fornecedor_id for i in achados if i.fornecedor_id), None)
        link = ("Ver fornecedor", f"/painel/fornecedores/{fid}") if fid else None
    else:
        texto = f"{_quantos(n)}, somando {brl(total)}."
    if any(i.duplicado_de for i in achados):
        texto += " Boletos repetidos aparecem na lista, mas não entram na soma."
    return Resposta(texto, entendi, achados[:MOSTRAR], link=link)


def _previsao(cfg: Config, p: Pedido, itens: list[cp.Item], brl) -> Resposta:
    hoje = cfg.hoje()
    faixa = intervalo(p.periodo, hoje) or (hoje, hoje + timedelta(days=30))
    ini, fim = max(faixa[0], hoje), faixa[1]
    chegaram = [i for i in itens if _aberto(i) and i.vencimento and ini <= i.vencimento <= fim]
    faltam = [e for e in ap.esperados(itens, hoje, fim) if e.data >= ini or ini == hoje]  # atrasada também falta chegar
    a, b = cp.somar(chegaram), sum((e.valor for e in faltam), Decimal(0))
    if faltam:
        texto = (f"Previsão de {brl(a + b)} até {fim:%d/%m/%Y}: {brl(a)} em boletos que já chegaram e {brl(b)} "
                 "em contas mensais que ainda devem chegar.")
    else:
        texto = (f"{brl(a)} em boletos que já chegaram, com vencimento até {fim:%d/%m/%Y}. Nenhuma outra conta mensal é "
                 "esperada: para prever, preciso de três meses seguidos do mesmo fornecedor.")
    return Resposta(texto, f"Previsão: {NOMES_PERIODO[p.periodo] or 'próximos 30 dias'}", chegaram[:MOSTRAR],
                    esperados=faltam[:MOSTRAR], link=("Ver relatórios", "/painel/relatorios"))


def _gastos(c: Connection, cfg: Config, p: Pedido, itens: list[cp.Item], nome: str | None, brl) -> Resposta:
    periodo = p.periodo if p.periodo != "todos" else "ano"
    achados = [i for i in selecionar(c, cfg, p.model_copy(update={"periodo": periodo, "situacao": "todos"}), itens, nome)
               if i.situacao in ("APROVADO", "PAGO")]
    linhas = ap.por_categoria(achados, ap.ensinadas(itens))
    entendi = f"Gastos aprovados e pagos, por categoria: {NOMES_PERIODO[periodo]}"
    if not linhas:
        return Resposta("Ainda não há boletos aprovados ou pagos nesse período.", entendi)
    return Resposta(f"O maior gasto é com {linhas[0][0]}: {brl(linhas[0][1])}, de um total de {brl(sum(v for _, v in linhas))}.",
                    entendi, linhas=linhas[:MOSTRAR], link=("Ver relatórios", "/painel/relatorios"))


# ------------------------------------------------------------ sobre o boleto aberto

def o_que_fazer(i: cp.Item, v: veredito.Veredito, u) -> str:
    """Próximo passo, pelas regras do sistema."""
    if i.situacao == "PAGO":
        return "Este boleto já foi pago. " + ("Avise o banco e o fornecedor agora." if v.resultado == "FALSO" else "Não há mais nada a fazer.")
    if i.situacao == "REJEITADO":
        return "Este boleto foi rejeitado e não deve ser pago."
    if v.resultado == "FALSO":
        return "Não pague. Avise o fornecedor por um telefone que você já tinha e rejeite o boleto."
    if v.resultado == "EM_ANALISE":
        return "Espere a leitura terminar. Costuma levar alguns segundos."
    if v.resultado == "NAO_VERIFICADO":
        return "O sistema não conseguiu ler. Peça ao fornecedor o PDF original e envie de novo."
    if i.adulteracoes:
        return f"O boleto está travado: {i.adulteracoes[0]}."
    if i.conta_situacao == "PENDENTE":
        return "Falta um aprovador confirmar a conta que recebe, na parte “Para onde vai o dinheiro”."
    if i.conta_situacao != "CONFIAVEL":
        quem = "cadastre-a" if u.perfil == "LANCADOR" else "peça a um lançador que a cadastre"
        return f"Confirme a conta com o fornecedor, por um telefone que você já tinha, e depois {quem} na parte “Para onde vai o dinheiro”."
    if i.situacao == "AGUARDANDO":
        return (("Confira os alertas com o fornecedor. " if v.resultado == "SUSPEITO" else "")
                + ("Se estiver tudo certo, você pode aprovar." if u.perfil == "APROVADOR" else "O próximo passo é de um aprovador."))
    if not i.banco_conferido:
        return "Está aprovado. Antes de pagar, é preciso digitar aqui o beneficiário e o valor que o banco mostrar."
    return "O beneficiário foi conferido no banco. Confirme o pagamento no banco e depois registre aqui."


def sobre_o_boleto(c: Connection, cfg: Config, u, doc_id: str, brl) -> Resposta:
    """Sem IA: numa resposta que decide um pagamento, um modelo pequeno troca papéis e condições."""
    i = cp.carregar(c, cfg, doc_id)
    if not i:
        return Resposta("Não encontrei este boleto.")
    v = veredito.julgar(i)
    motivos = " ".join(m.rstrip(".") + "." for m in v.motivos[:3])
    return Resposta(f"{v.titulo}. {motivos}\n\n{o_que_fazer(i, v, u)}", f"Boleto aberto: {i.emissor}, {brl(i.valor)}")


# ------------------------------------------------------------ entrada

class Ocupado(Exception):
    pass


def perguntar(c: Connection, cfg: Config, u, pergunta: str, doc_id: str | None, brl, atalho: str = "") -> Resposta:
    if atalho in ATALHOS:
        p = ATALHOS[atalho][1]
        if p.acao != "este_boleto":
            return executar(c, cfg, p, brl)
        return sobre_o_boleto(c, cfg, u, doc_id, brl) if doc_id else Resposta("Abra um boleto para perguntar sobre ele.")
    pergunta = mascarar_texto(" ".join(pergunta.split()))[:PERGUNTA_MAXIMA]
    if len(pergunta) < 3:
        return Resposta("Escreva sua pergunta ou escolha uma das sugestões.")
    if not _vez.acquire(blocking=False):
        raise Ocupado
    try:
        tela = "(há um boleto aberto na tela)" if doc_id else "(nenhum boleto aberto na tela)"
        p = ia.estruturado(cfg, Pedido, ROTEIRO, f"{pergunta} {tela}", ia.VAGA_CONVERSA, 110)
        if af.sem_acento(p.fornecedor).strip() not in af.sem_acento(pergunta):
            p.fornecedor = ""  # inventado
        if p.acima_de and not any(x.isdecimal() for x in pergunta):
            p.acima_de = 0
        if p.acao == "este_boleto" and doc_id:
            return sobre_o_boleto(c, cfg, u, doc_id, brl)
        if p.acao == "fora":
            return Resposta("Só respondo sobre boletos, fornecedores, gastos e o uso deste sistema.")
        if p.acao in ("explicar", "este_boleto"):
            return Resposta(ia.texto(cfg, AJUDA, f"Pergunta: {pergunta}"), da_ia=True)
        return executar(c, cfg, p, brl)
    except ia.IAIndisponivel:
        return Resposta("Não consegui responder agora. As sugestões prontas e a busca no topo continuam funcionando.")
    finally:
        _vez.release()


# ------------------------------------------------------------ o que merece atenção agora

@dataclass
class Prioridade:
    tom: str       # verm | amar | azul
    icone: str
    texto: str
    detalhe: str
    link: str


def prioridades(c: Connection, cfg: Config, itens: list[cp.Item], brl) -> list[Prioridade]:
    """Só fatos calculados, sem IA."""
    hoje, out = cfg.hoje(), []

    def nota(tom: str, icone: str, lista: list[cp.Item], fim: str, detalhe: str, link: str) -> None:
        if lista:
            n = len(lista)
            out.append(Prioridade(tom, icone, f"{_quantos(n)} {fim.replace('(s)', 's' if n > 1 else '').replace('(m)', 'm' if n > 1 else '')}",
                                  detalhe.format(valor=brl(sum((i.valor or Decimal(0) for i in lista), Decimal(0)))), link))
    abertos = [i for i in itens if _aberto(i)]
    com_data = [(i, (i.vencimento - hoje).days) for i in cp.devidos(abertos) if i.vencimento]
    nota("verm", "escudo", [i for i in abertos if suspeito(c, cfg, i)], "com alerta de fraude", "{valor} em risco. Confira antes de aprovar", "/painel/seguranca")
    nota("verm", "processando", [i for i, d in com_data if d < 0], "vencido(s)", "{valor}, com possível multa e juros", "/painel?dia=vencidos")
    nota("amar", "decidir", [i for i, d in com_data if 0 <= d <= 2 and i.situacao == "AGUARDANDO"], "sem aprovação vence(m) em até 2 dias",
         "{valor}", "/painel?aba=decidir")
    if n := af.pendentes(c):
        s = "s" if n > 1 else ""
        out.append(Prioridade("amar", "cadeado", f"{n} conta{s} de fornecedor para confirmar", "Os boletos ficam travados até lá", "/painel/fornecedores"))
    nota("amar", "copiar", [i for i in abertos if i.duplicado_de], "repetido(s)", "Risco de pagar {valor} duas vezes", "/painel?aba=decidir")
    for e in ap.esperados(itens, hoje, hoje + timedelta(days=3))[:2]:
        quando = "Devia vencer" if e.data >= hoje else "Devia ter vencido"
        out.append(Prioridade("azul", "calendario", f"{e.nome}: boleto do mês não chegou", f"{quando} em {e.data:%d/%m}, perto de {brl(e.valor)}",
                              f"/painel/boletos/{e.ultimo}"))
    return out[:5]
