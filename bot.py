import os
import asyncio
import time
import sqlite3
import mercadopago
from fastapi import FastAPI, Request
import uvicorn
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
MP_ACCESS_TOKEN = os.environ.get("MP_ACCESS_TOKEN")
VIP_CHANNEL_ID = int(os.environ.get("VIP_CHANNEL_ID"))
VALOR_VITALICIO = float(os.environ.get("VALOR_VITALICIO", "19.90"))
VALOR_MENSAL = float(os.environ.get("VALOR_MENSAL", "9.90"))

DIAS_MENSAL = 30
SEGUNDOS_MENSAL = DIAS_MENSAL * 86400

sdk = mercadopago.SDK(MP_ACCESS_TOKEN)
app = FastAPI()
tg_app = Application.builder().token(TELEGRAM_TOKEN).build()

conn = sqlite3.connect("pagamentos.db", check_same_thread=False)
conn.execute("""
    CREATE TABLE IF NOT EXISTS vendas (
        payment_id TEXT PRIMARY KEY,
        user_id INTEGER,
        plano TEXT,
        entregue INTEGER DEFAULT 0
    )
""")
conn.execute("""
    CREATE TABLE IF NOT EXISTS assinaturas (
        user_id INTEGER PRIMARY KEY,
        expira_em INTEGER,
        ativo INTEGER DEFAULT 1
    )
""")
conn.commit()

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

    conn.execute(
        "INSERT INTO vendas (payment_id, user_id, plano) VALUES (?, ?, ?)",
        (payment_id, user_id, plano)
    )
    conn.commit()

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
            cursor = conn.execute(
                "SELECT user_id, plano, entregue FROM vendas WHERE payment_id = ?",
                (payment_id,)
            )
            linha = cursor.fetchone()
            
            if linha and linha[2] == 0:
                user_id, plano, _ = linha
                conn.execute("UPDATE vendas SET entregue = 1 WHERE payment_id = ?", (payment_id,))

                agora = int(time.time())
                if plano == "mensal":
                    # Se já tinha assinatura ativa, soma 30 dias ao prazo restante
                    cur_sub = conn.execute("SELECT expira_em, ativo FROM assinaturas WHERE user_id = ?", (user_id,))
                    sub = cur_sub.fetchone()
                    base_tempo = sub[0] if (sub and sub[1] == 1 and sub[0] > agora) else agora
                    novo_vencimento = base_tempo + SEGUNDOS_MENSAL

                    conn.execute(
                        "INSERT OR REPLACE INTO assinaturas (user_id, expira_em, ativo) VALUES (?, ?, 1)",
                        (user_id, novo_vencimento)
                    )
                    aviso_plano = f"Seu acesso mensal é válido por **{DIAS_MENSAL} dias**."
                else:
                    # Garante que não seja removido caso tivesse assinatura mensal anterior
                    conn.execute("DELETE FROM assinaturas WHERE user_id = ?", (user_id,))
                    aviso_plano = "Seu acesso é **vitalício**."

                conn.commit()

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
        await asyncio.sleep(3600)  # Verifica a cada 1 hora
        agora = int(time.time())
        cursor = conn.execute("SELECT user_id FROM assinaturas WHERE ativo = 1 AND expira_em <= ?", (agora,))
        vencidos = cursor.fetchall()

        for (user_id,) in vencidos:
            try:
                # Remove do canal e desbane em seguida para permitir renovação futura
                await tg_app.bot.ban_chat_member(chat_id=VIP_CHANNEL_ID, user_id=user_id)
                await tg_app.bot.unban_chat_member(chat_id=VIP_CHANNEL_ID, user_id=user_id)
                conn.execute("UPDATE assinaturas SET ativo = 0 WHERE user_id = ?", (user_id,))
                conn.commit()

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
