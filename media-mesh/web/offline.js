// Page hors ligne : recharge l'application dès que le serveur répond de nouveau.
// (Un <meta http-equiv="refresh"> ne marche pas ici : avec une adresse en #/…, Chrome n'y voit qu'un
// saut d'ancre et ne recharge pas.)
setInterval(async () => {
  try {
    const r = await fetch("/healthz", { cache: "no-store" });
    if (r.ok) location.reload();
  } catch { /* toujours injoignable */ }
}, 10000);
