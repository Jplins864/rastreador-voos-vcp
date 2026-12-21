# Rastreador de Preços de Voos (`MAO` → `VCP`)

Rastreador automático de passagens aéreas de ida e volta entre **Manaus (`MAO`)** e **Campinas/Viracopos (`VCP`)** no Google Voos, com histórico persistido em SQLite e alertas push via [`ntfy.sh`](https://ntfy.sh).

## Regras Monitoradas

- **Rota:** `MAO` → `VCP` (ida e volta, 1 adulto, classe econômica, moeda `BRL`)
- **Combinações monitoradas (6 pares):**
  - **Ida:** `2027-02-14`, `2027-02-15`, `2027-02-16`
  - **Volta:** `2027-02-17`, `2027-02-18`
- **Coleta híbrida em duas camadas:**
  1. **HTTP SSR rápido (`AF_initDataCallback` / `ds:1`):** lê o JSON estruturado oficial do Google Voos em `/travel/flights?tfs=...`, extraindo tanto o **menor preço geral** quanto o **menor preço de voo direto (ida e volta sem escalas, `max_stops=0`)** e a **média do top 5**.
  2. **Fallback automático com Playwright (Chromium stealth):** caso o Google exija validação JS (`sgsync`) no IP do runner, abre o navegador headless com cookie de consentimento `SOCS`, intercepta a RPC `GetShoppingResults` e faz fallback para leitura do DOM.
- **Alertas instantâneos (`--check`, a cada 15 min):**
  - Geral: preço `<= R$ 1.450` (`TARGET_PRICE_BRL`) ou queda `>= 12%` abaixo da média móvel de 7 dias.
  - Voo direto: preço direto `<= R$ 1.550` (`TARGET_DIRECT_PRICE_BRL`) ou queda `>= 12%` abaixo da média móvel de 7 dias do direto.
  - Cooldown de `6h` por combinação (reenviando antes apenas se cair mais `R$ 50`).
- **Resumo diário (`--daily`, 09:00 BRT / 12:00 UTC):**
  - Consolida menor preço, menor voo direto, média dos mínimos e média do top 5 das últimas 24h.

## Teste Local

```bash
pip install requests playwright
python tracker_voos.py --check --daily --dry-run
```
