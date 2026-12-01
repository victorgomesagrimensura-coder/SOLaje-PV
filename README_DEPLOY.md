# SOLaje PV Online — Render + Neon

## O que foi incorporado
- Login e senha com sessão Flask e senha armazenada com hash.
- Primeiro usuário cadastrado vira Administrador; os seguintes entram como Usuário.
- Dashboard individual com projetos do próprio usuário.
- Botão + Novo projeto.
- Salvamento de metadados e resultado do cálculo no Neon PostgreSQL.
- Dashboard administrativo com usuários, projetos, análises e função mais usada.
- Telemetria de uso por função.
- Endpoint `/healthz` para o Render verificar a aplicação e o Neon.
- Motor original 2D/3D/desenho livre preservado.

## Render
1. Suba este projeto para um repositório Git.
2. Crie um Web Service no Render.
3. Use `requirements.txt` e `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --timeout 300`.
4. Configure `DATABASE_URL` com a connection string do Neon.
5. Configure `SECRET_KEY` com uma chave forte.

## Neon
A aplicação cria automaticamente as tabelas:
- `usuarios`
- `projetos`
- `uso_eventos`

O primeiro cadastro recebe acesso de Administrador.

## Observação de armazenamento
Os dados de conta, projetos e resultados ficam no Neon. Os arquivos de entrada/saída do motor continuam no diretório `uploads` do Render, como no projeto original. Para persistência definitiva de arquivos entre deploys, o próximo passo recomendado é conectar o `UPLOAD_FOLDER` a um storage externo (Cloudinary, S3/R2 ou equivalente), sem alterar o motor de cálculo.
