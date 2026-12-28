import './globals.css'

export const metadata = {
  title: 'Kalshi Bot',
  description: 'Model performance and orders',
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        <main>{children}</main>
      </body>
    </html>
  )
}
