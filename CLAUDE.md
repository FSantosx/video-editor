# Video Editor: contexto para o Claude

## Onde o projeto está

- **PC do dono (Windows):** `E:\code\projects\video-editor`. É onde o projeto roda de
  verdade (`desktop\Iniciar.bat`, interface em http://localhost:8765) e onde ficam
  `desktop\config.env` (chaves e configuração, fora do git) e os vídeos e cortes
  (`desktop\data`, ou o `DATA_DIR` do config.env).
- **Repositório:** github.com/FSantosx/video-editor (branch `main`).
- Tarefas que precisam dos vídeos, do `config.env`, da GPU ou do navegador logado no
  YouTube (robô de postagem) rodam nesse PC. Numa sessão na nuvem, só há o código.

## Comandos

- Testes do backend: `cd backend && python -m pytest -q` (precisa de `ffmpeg` no PATH).
- No PC: `desktop\Atualizar.bat` puxa o código novo e reinstala; `desktop\Iniciar.bat` sobe.

## Onde ler antes de mudar algo

- `ROADMAP.md`: estado atual, decisões, meta de monetização e próximos passos (agentes:
  Editor feito; Crítico, Curador, agendador e robô de postagem a fazer).
- `docs/YOUTUBE.md`: agenda de publicação e integração com o YouTube.
- `desktop/README.md`: instalação e configuração no PC.
- Ao mudar o jeito de gerar cortes, aumentar `PIPELINE_VERSION` em `backend/app/config.py`.
