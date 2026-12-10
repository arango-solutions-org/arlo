'use strict';
// Arlo's front door on the platform. The platform gateway answers 401 for every request to Arlo's
// route (/_service/uds/_db/<db>/arlo/) that carries no platform login, so Arlo cannot show a login
// page there itself. ArangoDB serves Foxx routes without a login, so this page lives here, at
// /_db/<db>/arlo/, and is the address people keep: it shows Arlo in a frame, and the sign-in form
// whenever the platform session is missing or has run out. /_db/<db>/arlo/<page> shows Arlo's
// <page>. It holds no secrets and does no server-side work: the browser logs in with the
// platform's own POST /_login (which sets the platform's session cookie).
const createRouter = require('@arangodb/foxx/router');
const router = createRouter();
module.context.use(router);

const page = (req, res) => {
  res.set('Cache-Control', 'no-cache');
  res.set('X-Frame-Options', 'DENY');
  res.set('X-Arlo-Shell', '2');  // Arlo's pages move here only when they see this (static/nav.js)
  res.sendFile(module.context.fileName('login.html'));
};
router.get('/', page).summary('Arlo (sign-in page and frame)');
router.get('/*', page).summary('Arlo (sign-in page and frame), any Arlo page');
