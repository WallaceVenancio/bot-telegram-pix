import os
import asyncio
import time
import mercadopago
import libsql_client
from fastapi import FastAPI, Request
import uvicorn
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
MP_ACCESS_TOKEN = os.environ.get("MP_ACCESS_TOKEN")
VIP_CHANNEL_ID = int(os.environ.get("VIP_CHANNEL_ID"))
VALOR_VITALICIO = float(os.environ.get("VALOR_VITALICIO", "19.90"))
VALOR_MENSAL = float(os.environ.get("VALOR_MENSAL", "9.90"))

TURSO_URL = os.environ.get("TURSO_URL").replace("libsql://", "https://")
TURSO_AUTH_TOKEN = os.environ.get("TURSO_AUTH_TOKEN")

DIAS_MENSAL = 30
SEGUNDOS_MENSAL = DIAS_MENSAL * 86400

sdk = mercadopago.SDK(MP_ACCESS_TOKEN)
app = FastAPI()
tg_app = Application.builder().token(TELEGRAM_TOKEN).build()
db = libsql_client.create_client_sync(url=TURSO_URL, auth_token=TURSO_AUTH_TOKEN)

db.execute("""
    CREATE TABLE IF NOT EXISTS vendas (
        payment_id TEXT PRIMARY KEY,
        user_id INTEGER,
        plano TEXT,
        entregue INTEGER DEFAULT 0
    )
""")
db.execute("""
    CREATE TABLE IF NOT EXISTS assinaturas (
        user_id INTEGER PRIMARY KEY,
        expira_em INTEGER,
        ativo INTEGER DEFAULT 1
    )
""")

@app.get("/")
@app.get("/ping")
async def manter_acordado():
    return {"status": "online"}

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    teclado = [
        [InlineKeyboardButton(f"📅 Plano Mensal (30 dias) - R$ {VALOR_MENSAL:.2f}", callback_data="comprar_mensal")],
        [InlineKeyboardButton(f"🔓 Acesso Vitalício - R$ {VALOR_VITALICIO:.2f}", callback_data="comprar_vitalicio")]
    ]
    await update.message.reply_text(
        "Bem-vindo! Escolha seu plano abaixo para liberar o acesso imediato ao canal VIP:",
        reply_markup=InlineKeyboardMarkup(teclado)
    )

async def gerar_pix(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    if query.data == "comprar_mensal":
        plano = "mensal"
        valor = VALOR_MENSAL
        descricao = "Assinatura Mensal Canal VIP (30 dias)"
    else:
        plano = "vitalicio"
        valor = VALOR_VITALICIO
        descricao = "Acesso Vitalicio Canal VIP"

    await query.edit_message_text("⏳ Gerando seu código Pix, aguarde um instante...")

    payment_data = {
        "transaction_amount": float(valor),
        "description": descricao,
        "payment_method_id": "pix",
        "payer": {
            "email": f"cliente_{user_id}@telegram.com"
        }
    }
    
    resultado = sdk.payment().create(payment_data)
    pagamento = resultado["response"]
    
    payment_id = str(pagamento["id"])
    copia_e_cola = pagamento["point_of_interaction"]["transaction_data"]["qr_code"]

    db.execute(
        "INSERT INTO vendas (payment_id, user_id, plano) VALUES (?, ?, ?)",
        [payment_id, user_id, plano]
    )

    await query.message.reply_text(
        f"✅ **Pix gerado ({descricao})!**\n\n"
        f"Copie o código abaixo, pague no aplicativo do seu banco e seu link único será enviado aqui automaticamente:\n\n"
        f"`{copia_e_cola}`",
        parse_mode="Markdown"
    )

tg_app.add_handler(CommandHandler("start", start))
tg_app.add_handler(CallbackQueryHandler(gerar_pix, pattern="^comprar_(mensal|vitalicio)$"))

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
            res = db.execute(
                "SELECT user_id, plano, entregue FROM vendas WHERE payment_id = ?",
                [payment_id]
            )
            
            if res.rows and res.rows[0][2] == 0:
                user_id = int(res.rows[0][0])
                plano = str(res.rows[0][1])
                db.execute("UPDATE vendas SET entregue = 1 WHERE payment_id = ?", [payment_id])

                agora = int(time.time())
                if plano == "mensal":
                    res_sub = db.execute("SELECT expira_em, ativo FROM assinaturas WHERE user_id = ?", [user_id])
                    if res_sub.rows and int(res_sub.rows[0][1]) == 1 and int(res_sub.rows[0][0]) > agora:
                        base_tempo = int(res_sub.rows[0][0])
                    else:
                        base_tempo = agora
                    novo_vencimento = base_tempo + SEGUNDOS_MENSAL

                    db.execute(
                        "INSERT OR REPLACE INTO assinaturas (user_id, expira_em, ativo) VALUES (?, ?, 1)",
                        [user_id, novo_vencimento]
                    )
                    aviso_plano = f"Seu acesso mensal é válido por **{DIAS_MENSAL} dias**."
                else:
                    db.execute("DELETE FROM assinaturas WHERE user_id = ?", [user_id])
                    aviso_plano = "Seu acesso é **vitalício**."

                link_unico = await tg_app.bot.create_chat_invite_link(
                    chat_id=VIP_CHANNEL_ID,
                    member_limit=1,
                    expire_date=agora + 86400
                )

                await tg_app.bot.send_message(
                    chat_id=user_id,
                    text=(
                        f"🎉 **Pagamento aprovado!**\n\n"
                        f"{aviso_plano}\n"
                        f"Aqui está o seu link exclusivo (válido para apenas **1 entrada**):\n"
                        f"{link_unico.invite_link}"
                    ),
                    parse_mode="Markdown"
                )

    return {"status": "ok"}

async def verificar_expiracoes():
    while True:
        await asyncio.sleep(3600)
        agora = int(time.time())
        res = db.execute("SELECT user_id FROM assinaturas WHERE ativo = 1 AND expira_em <= ?", [agora])

        for row in res.rows:
            user_id = int(row[0])
            try:
                await tg_app.bot.ban_chat_member(chat_id=VIP_CHANNEL_ID, user_id=user_id)
                await tg_app.bot.unban_chat_member(chat_id=VIP_CHANNEL_ID, user_id=user_id)
                db.execute("UPDATE assinaturas SET ativo = 0 WHERE user_id = ?", [user_id])

                await tg_app.bot.send_message(
                    chat_id=user_id,
                    text="⚠️ **Sua assinatura mensal de 30 dias venceu** e seu acesso ao canal VIP foi encerrado.\n\nEnvie /start a qualquer momento para renovar!"
                )
            except Exception as e:
                print(f"Erro ao remover usuário {user_id}: {e}")

@app.on_event("startup")
async def iniciar_bot():
    await tg_app.initialize()
    await tg_app.start()
    asyncio.create_task(tg_app.updater.start_polling())
    asyncio.create_task(verificar_expiracoes())

if __name__ == "__main__":
    porta = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=porta)
