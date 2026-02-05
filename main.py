import os
import logging
import json
import base64
import time
import io
import asyncio

from telegram import Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes
from openai import OpenAI
import psycopg2
from psycopg2 import OperationalError

# --- 1. CONFIGURACIÓN Y LOGS ---
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Cargar variables de entorno (Docker las inyecta aquí)
TOKEN = os.getenv("TELEGRAM_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
DB_HOST = os.getenv("DB_HOST", "db")
DB_NAME = os.getenv("POSTGRESQL_DATABASE", "contabilidad_db")
DB_USER = os.getenv("POSTGRESQL_USERNAME", "postgres")
DB_PASS = os.getenv("POSTGRESQL_PASSWORD", "mi_password_seguro")

# Cliente OpenAI
client = OpenAI(api_key=OPENAI_API_KEY)

# --- 2. GESTIÓN DE BASE DE DATOS ROBUSTA ---

def get_db_connection():
    """Crea una conexión nueva a la DB."""
    conn = psycopg2.connect(
        host=DB_HOST,
        database=DB_NAME,
        user=DB_USER,
        password=DB_PASS
    )
    return conn

def wait_for_db():
    """Espera a que Postgres esté listo antes de arrancar el bot."""
    max_retries = 10
    for i in range(max_retries):
        try:
            conn = get_db_connection()
            conn.close()
            logger.info("✅ Conexión exitosa a la Base de Datos.")
            return
        except OperationalError:
            logger.warning(f"⏳ La DB aún no está lista. Reintentando ({i+1}/{max_retries})...")
            time.sleep(2)
    raise Exception("❌ No se pudo conectar a la base de datos después de varios intentos.")

def init_db():
    """Crea la tabla si no existe."""
    query_create = """
    CREATE TABLE IF NOT EXISTS transferencias (
        id SERIAL PRIMARY KEY,
        monto VARCHAR(50),
        fecha VARCHAR(50),
        destinatario VARCHAR(255),
        nro_operacion VARCHAR(100),
        categoria VARCHAR(100),
        placa VARCHAR(20),
        glosa TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(query_create)
        conn.commit()
        cur.close()
        conn.close()
        logger.info("✅ Tabla 'transferencias' verificada/creada.")
    except Exception as e:
        logger.error(f"❌ Error creando tabla: {e}")

# --- 3. LÓGICA DE INTELIGENCIA ARTIFICIAL ---

def encode_image_from_bytes(image_bytes):
    """Codifica bytes de imagen a Base64 para OpenAI."""
    return base64.b64encode(image_bytes).decode('utf-8')

def analizar_voucher_con_ia(base64_image, caption_usuario):
    """Envía la imagen a GPT-4o-mini para extracción de datos."""
    
    prompt_system = """
    Eres un asistente contable experto. Analiza la imagen del comprobante y el texto del usuario.
    Extrae los datos en formato JSON estricto.
    Campos requeridos: monto, fecha, destinatario, nro_operacion, categoria, placa.
    Si la categoría no es clara, infiérela (ej: Combustible, Alimentos, Viajes).
    Si no encuentras un dato, pon null.
    """

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {
                    "role": "system", 
                    "content": prompt_system
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"Texto del usuario: {caption_usuario}"},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"}}
                    ],
                }
            ],
            response_format={ "type": "json_object" },
            temperature=0
        )
        content = response.choices[0].message.content
        return json.loads(content)
    except Exception as e:
        logger.error(f"Error en OpenAI: {e}")
        return None

# --- 4. MANEJADOR DEL BOT ---

async def procesar_mensaje(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.message.chat_id) != os.getenv("MI_CHAT_ID"):
        return  # Ignora a otros usuarios por seguridad
    user = update.message.from_user
    logger.info(f"📩 Mensaje recibido de {user.first_name}")

    # Verificar si hay foto
    if not update.message.photo:
        await update.message.reply_text("❌ Por favor envíame una imagen del voucher.")
        return

    msg_procesando = await update.message.reply_text("🤖 Procesando imagen con IA... (Esto puede tomar unos segundos)")

    try:
        # 1. Descargar imagen a memoria (BytesIO)
        photo_file = await update.message.photo[-1].get_file()
        byte_stream = io.BytesIO()
        await photo_file.download_to_memory(byte_stream)
        byte_stream.seek(0) # Volver al inicio del stream
        
        # 2. Convertir a Base64
        image_base64 = encode_image_from_bytes(byte_stream.read())
        
        # 3. Obtener texto del usuario (Caption)
        caption = update.message.caption or "Sin comentarios adicionales"

        # 4. Consultar a OpenAI
        datos = analizar_voucher_con_ia(image_base64, caption)

        if not datos:
            await msg_procesando.edit_text("⚠️ Hubo un error interpretando la imagen.")
            return

        # 5. Insertar en Base de Datos
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO transferencias (monto, fecha, destinatario, nro_operacion, categoria, placa, glosa)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            str(datos.get('monto')), 
            str(datos.get('fecha')), 
            str(datos.get('destinatario')), 
            str(datos.get('nro_operacion')), 
            str(datos.get('categoria')), 
            str(datos.get('placa')), 
            caption
        ))
        conn.commit()
        cur.close()
        conn.close()

        # 6. Respuesta final bonita
        respuesta = (
            f"✅ **Gasto Registrado**\n\n"
            f"💰 **Monto:** {datos.get('monto')}\n"
            f"📅 **Fecha:** {datos.get('fecha')}\n"
            f"🏷️ **Categoría:** {datos.get('categoria')}\n"
            f"🚗 **Placa:** {datos.get('placa') or 'N/A'}\n"
            f"🧾 **Operación:** {datos.get('nro_operacion')}\n\n"
            f"_Guardado en PostgreSQL correctamente._"
        )
        await msg_procesando.edit_text(respuesta, parse_mode="Markdown")

    except Exception as e:
        logger.error(f"Error procesando: {e}")
        await msg_procesando.edit_text(f"❌ Error crítico: {e}")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("👋 ¡Hola! Soy tu bot contable. Envíame una foto de un voucher y lo registraré en la base de datos.")


# --- 5. EJECUCIÓN ---

if __name__ == "__main__":
    # Esperar a la DB antes de iniciar el bot
    wait_for_db()
    init_db()

    # Iniciar Bot
    logger.info("🚀 Iniciando Bot de Telegram...")
    application = Application.builder().token(TOKEN).build()
    
    # Filtramos solo mensajes que contengan fotos
    application.add_handler(MessageHandler(filters.PHOTO, procesar_mensaje))

    # Y en la sección final, antes de application.run_polling():
    from telegram.ext import CommandHandler
    application.add_handler(CommandHandler("start", start))

    # Polling
    application.run_polling()