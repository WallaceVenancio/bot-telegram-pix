import os
import asyncio
import time
import sqlite3
import mercadopago
from fastapi import FastAPI, Request
import uvicorn
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

# Lê as configurações direto do painel do Render
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
MP_ACCESS_TOKEN = os.environ.get("MP_ACCESS_TOKEN")
VIP_CHANNEL_ID = int(os.environ.get("VIP_CHANNEL_ID"))
VALOR_VITALICIO = float(os.environ.get("VALOR_VITALICIO", "19.90"))

sdk = mercadopago.SDK(MP_ACCESS_TOKEN)
app = FastAPI()
tg_app = Application.builder().token(TELEGRAM_TOKEN).build()

conn = sqlite3.connect("pagamentos.db", check_same_thread=False)
conn.execute("""
    CREATE TABLE IF NOT EXISTS vendas (
        payment_id TEXT PRIMARY KEY,
        user_id INTEGER,
        entregue INTEGER DEFAULT 0
    )
""")
conn.commit()

@app.get("/")
@app.get("/ping")
async def manter_acordado():
    return {"status": "online"}

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    teclado = [[InlineKeyboardButton(f"🔓 Acesso Vitalício - R$ {VALOR_VITALICIO:.2f}", callback_data="comprar_vitalicio")]]
    await update.message.reply_text(
        "Bem-vindo! Escolha seu plano abaixo para liberar o acesso imediato ao canal VIP:",
        reply_markup=InlineKeyboardMarkup(teclado)
    )

async def gerar_pix(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    await query.edit_message_text("⏳ Gerando seu código Pix, aguarde um instante...")

    payment_data = {
        "transaction_amount": float(VALOR_VITALICIO),
        "description": "Acesso Vitalicio Canal VIP",
        "payment_method_id": "pix",
        "payer": {
            "email": f"cliente_{user_id}@telegram.com"
        }
    }
    
    resultado = sdk.payment().create(payment_data)
    pagamento = resultado["response"]
    
    payment_id = str(pagamento["id"])
    copia_e_cola = pagamento["point_of_interaction"]["transaction_data"]["qr_code"]

    conn.execute("INSERT INTO vendas (payment_id, user_id) VALUES (?, ?)", (payment_id, user_id))
    conn.commit()

    await query.message.reply_text(
        f"✅ **Pix gerado com sucesso!**\n\n"
        f"Copie o código abaixo, pague no aplicativo do seu banco e seu link único será enviado aqui automaticamente em segundos:\n\n"
        f"`{copia_e_cola}`",
        parse_mode="Markdown"
    )

tg_app.add_handler(CommandHandler("start", start))
tg_app.add_handler(CallbackQueryHandler(gerar_pix, pattern="comprar_vitalicio"))

@app.post("/webhook/pix")
async def webhook_pix(request: Request):
    dados = await request.json()
    
    payment_id = None
    if dados.get("type") == "payment" and "data" in dados:
        payment_id = str(dados["data"]["id"])
    elif "id" in dados and dados.get("topic") == "payment":
        payment_id = str(dados["id"])

    if payment_id:
        info = sdk.payment().get(payment_id)["response"]
        if info.get("status") == "approved":
            cursor = conn.execute("SELECT user_id, entregue FROM vendas WHERE payment_id = ?", (payment_id,))
            linha = cursor.fetchone()
            
            if linha and linha[1] == 0:
                user_id = linha[0]
                conn.execute("UPDATE vendas SET entregue = 1 WHERE payment_id = ?", (payment_id,))
                conn.commit()

                link_unico = await tg_app.bot.create_chat_invite_link(
                    chat_id=VIP_CHANNEL_ID,
                    member_limit=1,
                    expire_date=int(time.time()) + 86400
                )

                await tg_app.bot.send_message(
                    chat_id=user_id,
                    text=(
                        "🎉 **Pagamento aprovado!**\n\n"
                        "Aqui está o seu link exclusivo (ele funciona para apenas **1 entrada** e expira após o uso):\n"
                        f"{link_unico.invite_link}"
                    ),
                    parse_mode="Markdown"
                )

    return {"status": "ok"}

@app.on_event("startup")
async def iniciar_bot():
    await tg_app.initialize()
    await tg_app.start()
    asyncio.create_task(tg_app.updater.start_polling())

if __name__ == "__main__":
    porta = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=porta)