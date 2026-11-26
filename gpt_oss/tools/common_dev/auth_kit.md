## Auth kit manual

### Steps to deploy auth kit into new next.js application
1. run command: npm install @userin/auth-kit
2. run command: npm install jsonwebtoken mysql2 bcrypt
3. run command: npm i --save-dev @types/jsonwebtoke & npm i --save-dev @types/bcrypt
4. update next.config.ts with `serverExternalPackages: ["bcrypt"],` to `nextConfig` block
5. update package.json with `"build": "next build --webpack",` to `scripts` block
6. create route for `auth/login`, the following is the template:
```ts
import  db from "@/lib/db";
import { createLoginHandler } from "@userin/auth-kit/server";
import { RowDataPacket } from "mysql2";
import jwt from 'jsonwebtoken';

import bcrypt from "bcrypt";


const JWT_SECRET = process.env.JWT_SECRET || "default_secret_key";
export interface TokenPayload {
  id: string;
  username: string;
  role: string;
  lastLogin: string | null;
}
function generateToken(payload: TokenPayload): string {
  return jwt.sign(payload, JWT_SECRET, {
    expiresIn: '30m', // 30分鐘過期，與自動登出時間匹配
  });
}

export interface AccountRow extends RowDataPacket {
  id: string;
  username: string;
  role: string;
  lastLogin: string | null;
}

interface PublicUser {
  id: string;
  username: string;
  role: string;
  lastLogin: string | null;
}

interface AuthenticatedUser extends PublicUser {
  message?: string;
}


export const POST = createLoginHandler<AuthenticatedUser>({
  // 1. Authenticate the user against your database.
  authenticate: async ({ username, password }) => {
    const verifyCredentials = async (username: string, password: string): Promise<AuthenticatedUser | null> => {
        if (!username || !password) {
            return null;
        }
        
        const [rows] = await db.execute<AccountRow[]>(
        `SELECT * FROM account_management WHERE username = ?`,
        [username]
        );

        if (rows.length === 0) {
            return null;
        }

        const user = rows[0];

        const valid = await bcrypt.compare(password, user.password);
        
        if (!valid) {
            return null;
        }

        // Update last login
        await db.query(
        "UPDATE account_management SET lastLogin = NOW() WHERE id = ?",
        [user.id]
        );
        const tUser: AuthenticatedUser = {
            id: user.id,
            username: user.username,
            role: user.role,
            lastLogin: user.lastLogin,
            message: "Login successful",
        };

        return tUser;
    }
    return await verifyCredentials(username, password);
  },

  // 2. Create a session and return its token.
  createSession: async (user) => {
    return await generateToken(user);
  },

  toPublicUser: (user) =>{ return user; },

  // 3. Configure the session cookie.
  cookie: {
    name: "auth_token",
    maxAge: 60 * 60 * 24 * 7,
    path: "/",
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
  },
});
```
8. import `styles.css` for auth kit into layout.tsx
```tsx
import "@userin/auth-kit/styles.css";
```
9. update the `app/page.tsx`, template as below:
```tsx
"use client";
import { withBasePath } from "@/lib/basePath";
import { LoginPage } from "@userin/auth-kit";


export default function HomePage() {
  return (
    <LoginPage
      apiUrl={withBasePath("/api/auth/login")}
      initialRedirectUrl={"/contact-records"}
      onSuccess={(user) => {
        console.log("Auth kit login succeeded:", user.username);
      }}
    />
  );
}
```