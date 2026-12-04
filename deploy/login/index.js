'use strict';
// Arlo's sign-in page. The platform gateway answers 401 for every request to Arlo's route
// (/_service/uds/_db/<db>/arlo/) that carries no platform login, so Arlo cannot show a login
// page there itself. ArangoDB serves Foxx routes without a login, so this page lives here,
// at /_db/<db>/arlo/. It holds no secrets and does no server-side work: the browser logs in
// with the platform's own POST /_login (which sets the platform's session cookie) and goes on to Arlo.
const createRouter = require('@arangodb/foxx/router');
const router = createRouter();
module.context.use(router);

router.get('/', (req, res) => {
  res.set('Cache-Control', 'no-cache');
  res.set('X-Frame-Options', 'DENY');
  res.sendFile(module.context.fileName('login.html'));
}).summary('Arlo sign-in page');
