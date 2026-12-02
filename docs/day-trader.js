(() => {
  const euro = new Intl.NumberFormat('pt-PT', {style: 'currency', currency: 'EUR'});
  const percent = new Intl.NumberFormat('pt-PT', {style: 'percent', maximumFractionDigits: 2});
  const timestamp = new Intl.DateTimeFormat('pt-PT', {
    dateStyle: 'short', timeStyle: 'short', timeZone: 'Europe/Lisbon'
  });
  const status = document.getElementById('dayTraderStatus');

  function renderRows(id, rows) {
    const body = document.getElementById(id);
    body.replaceChildren(...rows.map(row => {
      const [bank, limit, cost] = row.scenario.split('/').map(Number);
      const tr = document.createElement('tr');
      const values = [
        [euro.format(bank), euro.format(limit), percent.format(cost)].join(' / '),
        Number.isFinite(row.balance) ? euro.format(row.balance) : 'Por apurar',
        Number.isFinite(row.pnl) ? euro.format(row.pnl) : 'Por apurar',
        Number.isInteger(row.closed) ? row.closed : 'Por apurar'
      ];
      for (const value of values) {
        const td = document.createElement('td');
        td.textContent = value;
        tr.append(td);
      }
      return tr;
    }));
  }

  fetch('day-trader-results.json', {cache: 'no-store'})
    .then(response => {
      if (!response.ok) throw new Error('Day Trader results unavailable');
      return response.json();
    })
    .then(data => {
      renderRows('dayTraderLive', data.paper);
      renderRows('dayTraderBacktest', data.backtest);
      const scan = data.observed_at
        ? `Última observação publicada em ${timestamp.format(new Date(data.observed_at))} (Lisboa). ${data.scanned} símbolos analisados, ${data.signals} sinais e ${data.missing} símbolos sem dados.`
        : 'Observação intradiária pendente.';
      status.textContent = data.close_date
        ? `Fecho verificado de ${data.close_date}. ${scan}`
        : `Primeiro fecho por apurar. ${scan}`;
    })
    .catch(() => { status.textContent = 'Resultados do Day Trader indisponíveis.'; });
})();
