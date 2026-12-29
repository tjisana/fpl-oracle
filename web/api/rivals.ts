/** Every private league scored live, with nearby rivals compared player by player. */
import { endpoint } from '../server/handler.js'
import { loadRivals } from '../server/load.js'

export default endpoint(() => loadRivals())
