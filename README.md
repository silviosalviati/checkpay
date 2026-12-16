# CheckPay AI

Validador de boletos e contas a pagar.

Monitora uma pasta, lê boletos em PDF ou imagem (com OCR), valida por regras determinísticas FEBRABAN, grava auditoria e avisa suspeitas de fraude no Google Chat. Uma IA local lê, classifica e responde perguntas, mas **não participa do veredito**.

> **`VALIDO` não significa autêntico.** Indica que o código é consistente e bate com o que foi impresso e com a referência, se houver. Um fraudador pode gerar um boleto consistente para a conta dele. Confirmar o registro exige consulta à CIP/DDA ou à API do banco, que este sistema **não** faz sozinho: ele exige que uma pessoa digite o beneficiário mostrado pelo banco antes do pagamento.

## Subir
```bash
cp .env.example .env        # preencha os 3 segredos: openssl rand -hex 32
docker compose up -d --build   # na primeira vez, baixa o modelo da IA (3 GB)
```
Crie o primeiro administrador do painel (a senha é pedida no terminal):
```bash
docker compose exec api python -m boleto_servico.usuarios criar-admin
```
Painel: http://127.0.0.1:8000. Documentação da API: `/docs`. Boletos também podem ser copiados para `dados/entrada/`.

## Veredito: verdadeiro ou falso
`GET /boletos/{id}` devolve `veredito` (`resultado`, `titulo`, `motivos`) e `conta_creditada`. O mesmo resultado aparece no topo do boleto no painel.

| Resultado | Quando |
|---|---|
| `FALSO` | Código adulterado, valor ou banco impresso diferente do código, barras diferentes da linha, conta bloqueada, registro ou arquivo alterado, ou o banco mostrou outro beneficiário |
| `SUSPEITO` | Conta diferente da habitual, valor fora do padrão, PDF de editor, boleto repetido, leitura ruim |
| `NAO_CONFIRMADO` | O código confere, mas a conta nunca foi confirmada |
| `PARECE_VERDADEIRO` | O código confere e a conta já foi confirmada para o fornecedor |
| `VERDADEIRO` | Além disso, o banco mostrou o beneficiário do cadastro |
| `NAO_VERIFICADO`, `EM_ANALISE` | Arquivo ilegível; leitura em andamento |

O arquivo sozinho pode provar que um boleto é falso, nunca que é verdadeiro.

**Para usar em outro sistema:** envie o arquivo em `POST /boletos` e leia o veredito em `GET /boletos/{id}`. As rotas pedem só a `API_KEY`, sem os usuários do painel. Para confirmar contas e conferir o banco a partir do outro sistema, chame as funções de `antifraude.py` (`propor_conta`, `decidir_conta`) e `contas_a_pagar.py` (`conferir_banco`).

## Painel de contas a pagar
As telas se atualizam sozinhas a cada 3 segundos, se algo mudou. Se a pessoa estiver digitando, aparece um aviso em vez da troca. O nome do sistema fica em `src/boleto_servico/__init__.py`.

| Perfil | Pode |
|---|---|
| Lançador | Enviar boletos, cadastrar a conta do fornecedor, conferir o beneficiário no banco, registrar o pagamento |
| Aprovador | Aprovar e rejeitar boletos, confirmar, recusar e bloquear contas |
| Administrador | Criar, desativar e redefinir a senha de usuários |

Todos consultam boletos, documentos originais e histórico. Cada pessoa tem um perfil só, e quem enviou ou aprovou não executa a etapa seguinte, mesmo que mude de perfil.

```
aguardando decisão ─> aprovado ─> pago
         └───────────────┴─> rejeitado (exige justificativa)
```
- `REVISAR` e boleto com alerta de fraude só são aprovados com justificativa. `INVALIDO`, `NAO_LIDO` e `ERRO` não podem ser aprovados.
- A visão geral soma o que está em aberto e vence nos próximos 14 dias, incluindo vencidos e sem contar repetidos. Clicar num dia filtra a lista.
- A linha digitável e o código de barras aparecem depois da aprovação e somem se surgir qualquer trava. A câmera do celular lê o código direto da tela do computador.
- "Pago" é um registro manual: o sistema não faz pagamentos.
- O documento original aparece como imagem e **sem máscara**. Cada página vista fica na auditoria com o usuário.
- A sessão dura 8 horas. Cinco senhas erradas bloqueiam a conta por 15 minutos.

**Acesso por outros computadores:** o Compose só publica em `127.0.0.1`. Para a equipe usar, ponha um proxy com HTTPS na frente, que preserve o cabeçalho `Host`, e defina `COOKIE_SEGURO=true`. Não exponha a porta 8000 diretamente: senhas e documentos passariam sem criptografia.

## IA local e aprendizado
O modelo Qwen3.5 4B (licença Apache 2.0) roda no próprio servidor pelo llama.cpp, sem placa de vídeo, numa rede do Docker sem saída para a internet. Reserve 5 GB de memória.

| A IA faz | Como é contida |
|---|---|
| Lê cada boleto já conferido: beneficiário, descrição, categoria e tentativa de desviar o pagamento | CPF e CNPJ vão mascarados. Só fica o que está escrito no documento; número inventado descarta o texto |
| Entende perguntas em português no Assistente | Ela devolve só um filtro. A busca e a soma são feitas pelo sistema, em modo de leitura |
| Tira dúvidas sobre as regras | Só com o texto de ajuda do sistema; resposta com número que não está nele é descartada. Pergunta sobre um boleto ("posso pagar?") é respondida pelo sistema, sem IA |

A leitura da IA só pode **acrescentar** alertas: nome de fornecedor conhecido com outro CNPJ (alto, exige dois aprovadores) e texto que manda pagar de outro jeito (médio). Com a IA desligada ou ocupada, conferência, aprovação e perguntas prontas continuam iguais.

**O que o sistema aprende**, por cálculo sobre o histórico e não por treino do modelo:
- valor, dia de vencimento e conta habituais de cada fornecedor, só com boletos aprovados por uma pessoa;
- contas mensais, após três meses seguidos: prevê as próximas e avisa quando uma não chega;
- categorias corrigidas pela equipe, que valem para os próximos boletos do fornecedor e servem de exemplo para a IA.

Num processador de notebook de 2 núcleos, a leitura leva de 20 a 35 segundos por boleto, em segundo plano, e uma pergunta escrita, de 7 a 20. As perguntas prontas respondem na hora. Para desligar, defina `IA_URL=` no `.env` e rode `docker compose stop ia analista`.

**Relatórios** mostra gasto por mês e categoria, valor barrado e contas esperadas, e exporta CSV para o Excel.

## Proteção contra fraude e invasão
| Ataque | Defesa |
|---|---|
| Boleto falso com o CNPJ e o layout do fornecedor, mas outra conta | A conta creditada é extraída do código de barras. Só paga em conta cadastrada por um lançador e confirmada por um aprovador, por fornecedor |
| Só a linha digitável ou só o código de barras foi trocado | As barras impressas são lidas e comparadas com a linha; o banco do cabeçalho também |
| Dados trocados direto no banco de dados | Cada boleto, fornecedor, bloqueio e usuário tem um selo (HMAC) na auditoria. Se não conferir, o boleto trava e o painel avisa. Recolocar uma versão antiga não funciona |
| Auditoria apagada ou reescrita | Cadeia de hashes e âncora em `dados/seguranca/ancoras.log`, fora do banco. Violada, nada é aprovado nem pago |
| PDF original trocado no disco | O SHA-256 é conferido antes de aprovar e de pagar |
| Vírus troca o código no computador de quem paga | O beneficiário mostrado pelo banco é comparado com o cadastro. Se for outro, a aprovação é cancelada |

Exigem **dois aprovadores**: valor a partir de `DUPLA_APROVACAO_ACIMA`, valor não identificado, conta confirmada há menos de `CARENCIA_HORAS` e boleto com alerta alto (conta diferente da habitual, conta de outro fornecedor, valor acima de 3 vezes a mediana, mesmo valor e vencimento com outro código, PDF feito em editor).

**Fornecedores** mostra o volume aprovado e pago por fornecedor e por conta creditada. Clicar numa conta abre o rastro: todos os boletos, fornecedores ligados, quem enviou e o SHA-256 de cada arquivo. **Segurança** refaz a conferência de tudo. O worker faz o mesmo a cada 5 minutos; pelo terminal: `docker compose exec worker python -m boleto_servico.vigilancia`.

**O que isto não cobre:**
- O login é só usuário e senha (mínimo de 6 caracteres, bloqueio após 5 erros). Quem tiver a senha age como a pessoa. Ao integrar, use o login do sistema principal.
- Quem controla o servidor inteiro tem a `AUDITORIA_CHAVE` e pode refazer os selos. Guarde cópia de `ancoras.log` em outro computador, e a chave fora do servidor.
- O painel não vê o pagamento. Alguém pode pagar por fora dele.
- Contas de intermediadores de pagamento atendem muitas empresas. Nelas, a conferência no banco é o que distingue o fornecedor do golpista.
- A conta é identificada em Banco do Brasil, Santander, Caixa, Inter, Bradesco, Itaú, Safra, Sicredi e Sicoob. Só Bradesco foi conferido com boleto real. Nos demais bancos, cada boleto exige confirmação própria.

**Restaurou um backup do banco:** a âncora vai acusar registros faltando. Depois de conferir que foi você, renomeie `ancoras.log`.

## Fluxo
```
dados/entrada/ ─┐
                ├─> worker: texto do PDF ou OCR ─> regras ─> Postgres (resultado + auditoria) ─> alerta no Google Chat
POST /boletos ──┘                                     └─> arquivo vai para processados/ ou erro/
```

1. O arquivo só é lido quando fica igual em duas varreduras seguidas, ou seja, quando a cópia terminou.
2. PDF com texto é lido direto, sem risco de erro de OCR. Se não houver linha digitável íntegra no texto, ou se for imagem, entra o Tesseract.
3. Uma leitura de OCR só é corrigida (`O`→`0`, espaço no meio do campo) se todos os dígitos verificadores conferirem depois.
4. Qualquer dúvida rebaixa `VALIDO` para `REVISAR`: várias linhas diferentes, páginas não lidas, referência ilegível ou boleto já recebido antes (exceto se o anterior foi bloqueado).

| Status | Significado |
|---|---|
| `VALIDO` | Nenhuma divergência relevante |
| `REVISAR` | Conferência humana necessária |
| `INVALIDO` | Divergência crítica: não pagar |
| `NAO_LIDO` | Nenhuma linha digitável encontrada |
| `ERRO` | Arquivo ilegível, formato não aceito ou falha repetida |

`PENDENTE` e `PROCESSANDO` são transitórios.

## Referência (recomendado)
Sem os dados esperados, só dá para verificar a consistência do próprio boleto. Para comparar com o pedido ou cadastro, grave `nome.ref.json` **antes** de `nome.pdf` na pasta, ou envie o campo `referencia` na API:

```json
{"documento_beneficiario": "11.222.333/0001-81", "valor": "1234.56", "vencimento": "2026-12-20", "banco": "341", "tolerancia_valor": "0.00"}
```
Todos os campos são opcionais. Campo desconhecido invalida a referência, para que um erro de digitação não desligue a conferência.

## PDF com senha
O sistema não tenta adivinhar senhas. Informe de um destes modos:
- **Senhas habituais:** `PDF_SENHAS='12345,11222'` no `.env`, testadas em ordem. Aplique com `docker compose up -d`.
- **Senha de um arquivo:** campo `senha_pdf` na referência, por exemplo `{"senha_pdf": "12345"}`.

A senha não é gravada no banco nem nos logs. Para reprocessar um arquivo que falhou, mova-o de `dados/erro/` para `dados/entrada/`.

## API
Todas as rotas, exceto `/saude`, exigem o cabeçalho `X-API-Key`.

| Rota | Uso |
|---|---|
| `POST /boletos` | Envia `arquivo` e, opcionalmente, `referencia`. Responde 202 com o `id` |
| `GET /boletos?status=&limite=&deslocamento=` | Lista |
| `GET /boletos/{id}` | Resultado completo |
| `GET /saude` | Estado da API e do banco |

```bash
curl -H "X-API-Key: $API_KEY" -F arquivo=@boleto.pdf -F 'referencia={"valor":"1234.56"}' http://127.0.0.1:8000/boletos
```

## Google Chat
O administrador liga em **Integrações**, colando o link do webhook do grupo. O grupo é avisado quando um boleto é negado por fraude: o sistema o considerou falso, o banco mostrou outro beneficiário ou um aprovador rejeitou marcando "Suspeita de fraude". O link só pode ser de `chat.googleapis.com`, nunca aparece na tela nem nos logs e, se for trocado direto no banco de dados, os alertas param e a Segurança avisa. Ele fica sem criptografia no banco: inclua-o no cuidado com os backups. A entrega é repetida com espera crescente, até 8 tentativas.

## Auditoria
A tabela `auditoria` recusa `UPDATE`, `DELETE` e `TRUNCATE` por trigger, e cada registro leva o HMAC do anterior. Alterar um registro ou removê-lo do meio quebra a cadeia. Remover os **últimos** registros é detectado pela âncora em disco.

## LGPD
| Onde | Tratamento |
|---|---|
| Banco, API, auditoria, notificações, logs do worker | CPF `***.982.247-**`, CNPJ `11.222.333/****-**`, inclusive em nomes de arquivo |
| Texto lido do boleto | Só em memória, nunca gravado |
| Arquivo `.ref.json` | Apagado após o processamento |
| Arquivo original | Guardado **sem máscara e sem criptografia** em `processados/` e `erro/`; apagado após `RETENCAO_DIAS` (padrão 90) |
| Linha digitável | Completa no banco e na API; não vai nas notificações |

Cabe a quem opera: definir base legal e prazo de retenção, usar disco criptografado, restringir o acesso à pasta e aos backups e pôr HTTPS na frente da API antes de expô-la (o Compose só publica em `127.0.0.1`). Nomes de pessoas em nomes de arquivo não são mascarados.

## Testes
```bash
docker compose --profile testes build testes && docker compose run --rm --no-deps testes   # completo, com OCR
pip install -e ".[dev]" && pytest -q                                                        # sem Tesseract, pula os de OCR
```

## Regras e severidade
| Regra | Severidade |
|---|---|
| Tamanho/tipo inválido, DV de campo/bloco, DV geral, moeda ≠ 9 | CRITICA |
| Código de barras lido ≠ linha digitável | CRITICA |
| Valor codificado ≠ impresso, ou ≠ esperado além da tolerância | CRITICA |
| Banco ≠ esperado ou ≠ impresso | CRITICA |
| CPF/CNPJ com DV inválido ou ≠ cadastro; raiz CNPJ (arrecadação seg. 6) ≠ esperado | CRITICA |
| Banco fora da tabela COMPE; vencimento codificado ≠ impresso; documento ausente | ALTA |
| Vencimento ≠ esperado; nome do beneficiário ≠ cadastro | MEDIA |
| Vencido; valor zerado (em aberto) | BAIXA |

Status: qualquer CRITICA → `INVALIDO`; ALTA/MEDIA → `REVISAR`; só BAIXA ou nada → `VALIDO`.

## Suposições e limites
1. Tabela COMPE parcial: banco fora dela cai em `REVISAR`. Em produção, use a lista de participantes do STR do BCB.
2. Valor e vencimento impressos só divergem se o dado do código não aparecer em nenhum lugar do documento, porque a posição dos campos varia por banco.
3. O CPF/CNPJ do beneficiário é procurado entre os rótulos "Beneficiário/Cedente" e "Pagador/Sacado", e só vale com pontuação ou logo após "CPF"/"CNPJ". Números soltos de 11 dígitos, como o Nosso Número, são ignorados. O nome do beneficiário é lido só pela IA e não entra na conferência das regras.
4. Em documento com vários boletos (carnê), só o primeiro é validado e o status é no máximo `REVISAR`.
5. A imagem do código de barras só é comparada quando está legível; a tela avisa quando não está.
6. O fator de vencimento é desambiguado por uma janela de −3000/+5500 dias.
7. Rode um único worker. As tabelas são criadas na subida, sem ferramenta de migração: adote o Alembic antes da primeira mudança de esquema.
# checkpay
