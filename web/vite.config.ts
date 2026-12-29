import path from 'node:path'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig, type Plugin } from 'vite'

/** On a laptop, serves web/api the way Vercel does, so `npm run dev` is the whole site. */
function localFunctions(): Plugin {
  return {
    name: 'local-functions',
    configureServer(server) {
      server.middlewares.use('/api', async (req, res, next) => {
        const name = /^\/([a-z]+)(?:\?.*)?$/.exec(req.url ?? '')?.[1]
        if (!name) return next()
        const body: Buffer[] = []
        for await (const chunk of req) body.push(chunk as Buffer)
        try {
          const fn = await server.ssrLoadModule(`/api/${name}.ts`)
          const answer: Response = await fn.default.fetch(
            new Request(`http://localhost/api/${name}`, {
              method: req.method,
              headers: { cookie: req.headers.cookie ?? '' },
              body: body.length ? Buffer.concat(body) : undefined,
            }),
          )
          res.statusCode = answer.status
          answer.headers.forEach((value, key) => res.setHeader(key, value))
          res.end(await answer.text())
        } catch (e) {
          next(e)
        }
      })
    },
  }
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), tailwindcss(), localFunctions()],
  resolve: {
    alias: { '@': path.resolve(import.meta.dirname, './src') },
  },
})
