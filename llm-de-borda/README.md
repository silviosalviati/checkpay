# LLMs de borda

Modelos de linguagem pequenos, que rodam em computador comum, sem placa de vídeo e sem internet. O GitHub recusa arquivos acima de 100 MB, então cada modelo fica guardado em partes de 45 MB.

| Modelo | Tamanho | Memória sugerida | Indicado para | Licença |
|---|---|---|---|---|
| `Qwen3.5-4B-Q4_K_M` (Alibaba) | 3,0 GB | 5 GB | Melhor qualidade; é o usado pelo CheckPay AI | Apache 2.0 |
| `MiniCPM5-2B-Q4_K_M` (OpenBMB) | 1,6 GB | 3 GB | Máquinas mais fracas: metade do tamanho, qualidade próxima | Apache 2.0 |

São os dois mais bem colocados até 4 bilhões de parâmetros no índice da [Artificial Analysis](https://artificialanalysis.ai/models/open-source/tiny) consultado em dezembro de 2026.

Os arquivos são GGUF, o formato do [llama.cpp](https://github.com/ggml-org/llama.cpp).

## Juntar (depois de clonar)
Precisa só do Python 3.11 ou mais novo.

```bash
cd llm-de-borda
python3 juntar.py                       # todos
python3 juntar.py MiniCPM5-2B-Q4_K_M    # só um
python3 juntar.py --conferir            # só confere, sem gravar
```

O arquivo inteiro aparece em `modelos/`. Cada parte é conferida pelo SHA-256: se alguma faltar ou vier corrompida, o programa diz qual é e não grava nada.

Para o CheckPay AI usar o modelo sem baixá-lo da internet, rode na raiz do projeto, antes de subir o sistema:

```bash
python3 llm-de-borda/juntar.py Qwen3.5-4B-Q4_K_M --destino modelos
```

## Quebrar (para incluir outro modelo)
```bash
python3 quebrar.py modelos/OutroModelo.gguf
python3 quebrar.py modelos/OutroModelo.gguf --mb 20   # partes menores
```

As partes vão para `partes/OutroModelo/`, com um `manifesto.json` que o `juntar.py` usa. Antes de publicar um modelo, confira se a licença permite redistribuir.

## Enviar para o GitHub
O GitHub recusa envios acima de 2 GB. Por isso, envie um lote por vez, a partir desta pasta:

```bash
git add ../.dockerignore .gitignore .gitattributes README.md *.py partes/MiniCPM5-2B-Q4_K_M
git commit -m "LLMs de borda: scripts e MiniCPM5 2B" && git push

git add partes/Qwen3.5-4B-Q4_K_M/*.parte-0[0-2]*
git commit -m "LLMs de borda: Qwen3.5 4B, lote 1 de 2" && git push

git add partes/Qwen3.5-4B-Q4_K_M
git commit -m "LLMs de borda: Qwen3.5 4B, lote 2 de 2" && git push
```

Espere cada `git push` terminar antes do próximo.

**Antes de enviar, saiba que:**
- O histórico do git não esquece. Apagar um modelo depois não diminui o repositório, e cada versão nova soma o tamanho inteiro.
- O GitHub recomenda manter o repositório abaixo de 5 GB. Os dois modelos juntos somam 4,6 GB.
- Quem clonar baixa tudo. Se o repositório também tem código, considere um separado só para os modelos.
