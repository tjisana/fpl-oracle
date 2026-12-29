/** Reads the engine's files: from S3 in production, from a folder on a laptop. */
import { readFile, readdir } from 'node:fs/promises'
import path from 'node:path'
import { GetObjectCommand, ListObjectsV2Command, NoSuchKey, S3Client, S3ServiceException } from '@aws-sdk/client-s3'
import { awsCredentialsProvider } from '@vercel/oidc-aws-credentials-provider'
import { required } from './env.js'

export interface Store {
  /** The parsed file, or null when it does not exist. */
  json<T>(key: string): Promise<T | null>
  /** Run ids under runs/, oldest first. Ids start with a UTC timestamp. */
  runIds(since: Date): Promise<string[]>
}

/** "20261228T2045": run ids sort by time, so this is where a listing starts. */
export function runIdPrefix(d: Date): string {
  return d.toISOString().replace(/[-:]/g, '').slice(0, 13)
}

export function folderStore(root: string): Store {
  return {
    async json<T>(key: string) {
      try {
        return JSON.parse(await readFile(path.join(root, key), 'utf8')) as T
      } catch (e) {
        if ((e as NodeJS.ErrnoException).code === 'ENOENT') return null
        throw e
      }
    },
    async runIds(since) {
      const names = await readdir(path.join(root, 'runs'))
      return names.filter((n) => /^\d{8}T/.test(n) && n >= runIdPrefix(since)).sort()
    },
  }
}

function s3Store(): Store {
  const bucket = required('FPL_ORACLE_DATA_BUCKET')
  const client = new S3Client({
    region: process.env.DATA_REGION ?? 'us-east-1',
    credentials: awsCredentialsProvider({ roleArn: required('AWS_ROLE_ARN') }),
  })
  return {
    async json<T>(key: string) {
      try {
        const out = await client.send(new GetObjectCommand({ Bucket: bucket, Key: key }))
        return JSON.parse(await out.Body!.transformToString()) as T
      } catch (e) {
        if (e instanceof NoSuchKey) return null
        // S3 can say this instead of "not found" when listing is limited by prefix.
        if (e instanceof S3ServiceException && e.name === 'AccessDenied') {
          console.warn(`No access to ${key}, treated as missing`)
          return null
        }
        throw e
      }
    },
    async runIds(since) {
      const ids: string[] = []
      let token: string | undefined
      do {
        const page = await client.send(
          new ListObjectsV2Command({
            Bucket: bucket,
            Prefix: 'runs/',
            Delimiter: '/',
            StartAfter: `runs/${runIdPrefix(since)}`,
            ContinuationToken: token,
          }),
        )
        for (const p of page.CommonPrefixes ?? []) ids.push(p.Prefix!.split('/')[1])
        token = page.NextContinuationToken
      } while (token)
      return ids.filter((n) => /^\d{8}T/.test(n)).sort()
    },
  }
}

let store: Store | undefined
export function getStore(): Store {
  store ??= process.env.DATA_DIR ? folderStore(process.env.DATA_DIR) : s3Store()
  return store
}
