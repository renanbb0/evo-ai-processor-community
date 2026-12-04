"""Agente da Bee: consulta a plataforma da Bee Delivery pelo MCP dela e age nela só com a confirmação de uma pessoa.

Portado do CRM operacional da Bee (`back/bee_crm/integracao_bee` e `back/bee_crm/agente`), adaptado ao processador
da Evo: assíncrono (httpx + asyncio), configuração cifrada na tabela `bee_configuracao`, CRM lido pela API da Evo com
o token de quem pergunta. Contrato: seção "18. Agente da Bee" do `docs/api.md` do front.

Regras que valem para o pacote inteiro:
- Nenhum GET chama a Bee. Só as duas rotas de pergunta e `configuracao/testar` leem; só `acoes/:id/confirmar` escreve.
- Toda chamada à Bee passa por `chamadas.chamar`: lista fechada de ferramentas, disjuntor tirado do registro
  (`bee_chamadas`), registro sem token e sem corpo.
- A chave e o refresh da Bee só existem cifrados no banco e no cabeçalho Authorization; nunca em log, resposta ou erro.
- Dado do cliente final (telefone, documento, e-mail, endereço de entrega, nome, foto, códigos do pedido) não vai
  para a resposta, para o banco nem para a IA.
"""
