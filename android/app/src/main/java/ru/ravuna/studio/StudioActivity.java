package ru.ravuna.studio;

import android.app.*;
import android.content.*;
import android.graphics.*;
import android.graphics.drawable.*;
import android.net.Uri;
import android.os.*;
import android.text.*;
import android.view.*;
import android.widget.*;
import org.json.*;
import java.util.UUID;
import java.util.concurrent.*;
import java.util.function.Consumer;
import static ru.ravuna.studio.RavunaApi.body;

public final class StudioActivity extends Activity {
    private static final int PAPER=0xfff8f5f0, INK=0xff242127, DIM=0xff60586a, LILAC=0xffe9e2ee;
    private static final String[] KINDS={"general","archive","together","card","shoot","wb","ozon","ozon","ad"};
    private static final String[] NAMES={"Видео из фотографии","Оживление архивных фото","Совместное фото",
        "Видеооткрытка","Живая фотосессия","Wildberries · 9:16","Ozon · 3:4","Ozon · 1:1","Видео для бизнеса"};
    private static final ExecutorService IO=Executors.newSingleThreadExecutor();
    private RavunaApi api;
    private LinearLayout page;
    private ScrollView scroll;
    private String mode, key;
    private Uri source;
    private EditText brief;
    private String draft="";
    private int kind;
    private boolean busy, returning, active;
    private JSONObject account;
    private final Handler timer=new Handler(Looper.getMainLooper());
    private final Runnable refresh=()->{if(active && !busy && mode.equals("account"))loadAccount();};

    private int dp(int n){return Math.round(getResources().getDisplayMetrics().density*n);}
    private GradientDrawable box(int color){
        GradientDrawable d=new GradientDrawable();d.setColor(color);d.setCornerRadius(dp(18));return d;
    }
    private void add(View v,int height){
        LinearLayout.LayoutParams p=new LinearLayout.LayoutParams(-1,height<0?height:dp(height));
        p.topMargin=dp(12);page.addView(v,p);
    }
    private TextView text(String value,int sp,int color){
        TextView t=new TextView(this);t.setText(value);t.setTextSize(sp);t.setTextColor(color);
        t.setLineSpacing(dp(2),1);add(t,-2);return t;
    }
    private void button(String value,boolean main,Runnable f){
        TextView t=text(value,16,main?Color.WHITE:INK);t.setGravity(Gravity.CENTER);
        t.setTypeface(Typeface.create("sans-serif-medium",0));
        t.setPadding(dp(12),dp(13),dp(12),dp(13));t.setMinHeight(dp(50));
        t.setBackground(box(main?INK:LILAC));t.setFocusable(true);
        t.setOnClickListener(v->{if(!busy)f.run();});
    }
    private void picture(Bitmap bitmap){
        ImageView p=new ImageView(this);p.setBackground(box(Color.WHITE));p.setClipToOutline(true);
        p.setScaleType(ImageView.ScaleType.FIT_CENTER);p.setImageBitmap(bitmap);add(p,240);
    }
    private void screen(String title){
        timer.removeCallbacks(refresh);
        if(brief!=null)draft=brief.getText().toString();
        brief=null;page.removeAllViews();scroll.scrollTo(0,0);
        TextView back=text("‹   Ravuna",17,DIM);back.setMinHeight(dp(44));back.setGravity(Gravity.CENTER_VERTICAL);
        back.setOnClickListener(v->finish());
        text(title,27,INK).setTypeface(Typeface.SERIF);
    }
    private EditText field(String hint,int type){
        EditText t=new EditText(this);t.setInputType(type);t.setTextColor(INK);t.setHint(hint);
        t.setBackground(box(Color.WHITE));t.setPadding(dp(16),dp(13),dp(16),dp(13));
        t.setSaveEnabled(false);add(t,-2);return t;
    }
    private void note(String s){Toast.makeText(this,s,Toast.LENGTH_LONG).show();}
    private void link(String url){
        try{startActivity(new Intent(Intent.ACTION_VIEW,Uri.parse(url)));}
        catch(ActivityNotFoundException ex){note("Чтобы открыть ссылку, нужен браузер.");}
    }

    @Override public void onCreate(Bundle b){
        super.onCreate(b);
        api=new RavunaApi(this);
        mode=b==null?getIntent().getStringExtra("mode"):b.getString("mode");
        source=b==null?getIntent().getData():b.getParcelable("source");
        kind=b==null?0:b.getInt("kind");
        if(b!=null){draft=b.getString("draft","");key=b.getString("key");}
        scroll=new ScrollView(this);scroll.setBackgroundColor(PAPER);
        if(Build.VERSION.SDK_INT>=35)scroll.setOnApplyWindowInsetsListener((v,i)->{
            Insets a=i.getInsets(WindowInsets.Type.systemBars()|WindowInsets.Type.displayCutout()|WindowInsets.Type.ime());
            v.setPadding(a.left,a.top,a.right,a.bottom);return i;
        });
        page=new LinearLayout(this);page.setOrientation(LinearLayout.VERTICAL);
        int pad=Math.max(dp(20),(getResources().getDisplayMetrics().widthPixels-dp(520))/2);
        page.setPadding(pad,dp(8),pad,dp(36));scroll.addView(page);setContentView(scroll);
        if(api.signedIn())loadAccount();else login();
    }
    @Override protected void onSaveInstanceState(Bundle b){
        b.putString("mode",mode);b.putString("key",key);b.putParcelable("source",source);
        b.putInt("kind",kind);b.putString("draft",brief==null?draft:brief.getText().toString());
        super.onSaveInstanceState(b);
    }
    @Override protected void onPause(){active=false;timer.removeCallbacks(refresh);super.onPause();}
    @Override protected void onResume(){
        super.onResume();active=true;
        if(returning && !busy){returning=false;loadAccount();}
    }

    private <T> void run(String title,Callable<T> work,Consumer<T> success){
        if(busy)return;
        busy=true;
        screen(title);add(new ProgressBar(this),48);
        IO.execute(()->{
            try{
                T result=work.call();
                runOnUiThread(()->{
                    if(isDestroyed()||isFinishing())return;
                    busy=false;success.accept(result);
                });
            }catch(Exception|OutOfMemoryError e){
                String msg=e instanceof RavunaApi.Notice?e.getMessage():
                    "Не удалось связаться со студией. Проверьте подключение и статус заказа перед повтором.";
                runOnUiThread(()->{
                    if(isDestroyed()||isFinishing())return;
                    busy=false;
                    screen("Запрос не завершён");text(msg,16,DIM);
                    if(api.signedIn()){
                        button("Мои работы",true,this::works);
                        if(!mode.equals("account"))button("К описанию",false,this::loadAccount);
                    }else button("Ко входу",true,this::login);
                });
            }
        });
    }
    private void login(){
        screen("Ravuna · закрытый тест");
        text("Тестовые фото и видео. Оплата имитируется, деньги не списываются. Используйте синтетические снимки.",15,DIM);
        text("Сохраните логин и пароль, чтобы открывать свои работы на другом устройстве.",15,DIM);
        EditText login=field("Логин",InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        EditText pass=field("Пароль · от 10 символов",InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);
        button("Войти",true,()->auth(login,pass,false,""));
        EditText invite=field("Приглашение · только при регистрации",InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);
        button("Создать аккаунт",false,()->auth(login,pass,true,invite.getText().toString().trim()));
    }

    private void auth(EditText login,EditText pass,boolean register,String invite){
        String name=login.getText().toString().trim().toLowerCase(java.util.Locale.ROOT);
        String password=pass.getText().toString();
        if(!name.matches("[a-z0-9._-]{4,40}") || password.length()<10 || password.length()>128){
            note("Логин: 4–40 символов a–z, 0–9, точка, дефис или _. Пароль: от 10 до 128 символов.");return;
        }
        run("Вход в студию",()->{api.signIn(register,name,password,invite);return true;},unused->loadAccount());
    }
    private void loadAccount(){
        run("Открываем студию",()->api.call("account",body()),info->{
            account=info;
            if(!info.optBoolean("closed")){api.forget();screen("Закрытый тест недоступен");return;}
            if(mode.equals("account"))dashboard();
            else requireDocs(this::order);
        });
    }
    private void requireDocs(Runnable next){
        if(account.optBoolean("offer") && account.optBoolean("consent")){next.run();return;}
        screen("Условия Ravuna");
        if(account.optString("policy").isEmpty()){
            text("Документы временно недоступны. Отправка фото отключена.",16,DIM);return;
        }
        button("Оферта · "+account.optString("revision"),false,()->link("https://ravuna.ru/legal/offer.html"));
        button("Согласие на обработку данных",false,()->{
            String url=account.optString("consentUrl");
            if(url.startsWith("https://ravuna.ru/legal/"))link(url);
        });
        button("Политика конфиденциальности",false,()->link("https://ravuna.ru/legal/privacy.html"));
        CheckBox offer=new CheckBox(this),consent=new CheckBox(this);
        offer.setText("Принимаю условия публичной оферты");
        consent.setText("Даю согласие на обработку персональных данных");
        offer.setChecked(account.optBoolean("offer"));consent.setChecked(account.optBoolean("consent"));
        if(!offer.isChecked())add(offer,-2);
        if(!consent.isChecked())add(consent,-2);
        button("Продолжить",true,()->{
            if(!offer.isChecked()||!consent.isChecked()){note("Подтвердите оба документа.");return;}
            run("Сохраняем выбор",()->{
                JSONObject packet=body("revision",account.getString("revision"),"policy",account.getString("policy"));
                packet.put("offer",true);packet.put("consent",true);
                api.call("accept",packet);
                return api.call("account",body());
            },info->{account=info;if(info.optBoolean("consent")&&info.optBoolean("offer"))next.run();else loadAccount();});
        });
    }
    private void works(){mode="account";loadAccount();}
    private void order(){
        boolean video=mode.equals("video");
        screen(video?"Видео из фото":mode.equals("photo")?"Обработка фото":mode);
        text("Тестовый режим · деньги не списываются, реальная ИИ-обработка выключена.",14,DIM);
        if(video){
            button(NAMES[kind]+"   ▾",false,()->new AlertDialog.Builder(this).setTitle("Направление")
                    .setItems(NAMES,(dialog,i)->{kind=i;key=null;order();}).show());
            text((KINDS[kind].equals("ozon")?"8 секунд":"6 секунд")+" · MP4 · 199 ₽",15,DIM);
        }else text("Доступно обработок: "+account.optInt("edits"),15,DIM);
        if(source!=null){
            try{picture(api.decode(source,640));}
            catch(Exception e){source=null;note("Выберите снимок заново.");}
        }
        button(source==null?"＋  Выбрать фото":"Заменить фото",false,()->{
            try{startActivityForResult(new Intent(Intent.ACTION_OPEN_DOCUMENT).setType("image/*")
                    .addCategory(Intent.CATEGORY_OPENABLE),21);}
            catch(ActivityNotFoundException ex){note("Галерея недоступна.");}
        });
        text(video?"Опишите движение и, если хотите, музыку или реплику.":"Что изменить на фотографии?",16,INK);
        brief=field(video?"Например, вокруг падает снег":"Опишите результат своими словами",
                InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_FLAG_MULTI_LINE|InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        brief.setMinLines(3);brief.setGravity(Gravity.TOP);brief.setText(draft);
        text("Отправляйте только те снимки, на использование которых у вас есть права.",13,DIM);
        if(!video && account.optInt("edits")==0)button("Выбрать пакет",true,this::works);
        else button(video?"Оформить заказ · 199 ₽":"Обработать фото",true,()->submit(video));
        button("Мои работы и баланс",false,this::works);
    }

    @Override protected void onActivityResult(int request,int result,Intent data){
        super.onActivityResult(request,result,data);
        if(request==21 && result==RESULT_OK && data!=null && data.getData()!=null && account!=null){
            source=data.getData();key=null;order();
        }
    }

    private static String unique(){return UUID.randomUUID().toString().replace("-","");}
    private void submit(boolean video){
        String prompt=brief.getText().toString();
        if(source==null || prompt.trim().isEmpty()){note("Добавьте фото и описание.");return;}
        if(video && prompt.codePointCount(0,prompt.length())>400){note("Сократите описание до 400 символов.");return;}
        if(key==null || !prompt.equals(draft))key=unique();
        String profile=kind==5?"wb-v1":kind==6?"ozon-portrait-v1":kind==7?"ozon-square-v1":"vertical-v1";
        JSONObject data=body("key",key,"kind",KINDS[kind],"profile",profile,"prompt",prompt);
        Uri image=source;
        if(video)run("Готовим заказ",()->{api.attach(data,image);return api.call("video",data);},this::checkout);
        else run("Обрабатываем фотографию",()->{api.attach(data,image);return api.preview("photo",data);},
            bitmap->{screen("Результат");picture(bitmap);button("К моим работам",true,this::works);});
    }

    private void checkout(JSONObject response){
        mode="account";
        String checkout=response.optString("checkout");
        if(!checkout.matches("[a-f0-9]{32}")){works();return;}
        screen("Тестовая оплата");
        text("Деньги не списываются. Покупка появится только в тестовом аккаунте.",16,DIM);
        button("Подтвердить тестовую оплату",true,()->run("Проверяем оплату",
            ()->api.call("test-payment",body("checkout",checkout)),result->works()));
        button("К работам",false,this::works);
    }

    private void pair(){
        screen("Связать с MAX");
        text("Это необязательно. Баланс и работы MAX не переносятся в тестовый аккаунт.",15,DIM);
        EditText password=field("Пароль Android",InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);
        button("Запросить код",true,()->{
            String value=password.getText().toString();
            run("Проверяем аккаунт",()->api.call("pair",body("password",value)),answer->{
                screen("Подтвердите владение MAX");
                text("В течение 10 минут отправьте этот код через обратную связь Ravuna в своём MAX и сообщите оператору. Не пересылайте код другим людям.",16,DIM);
                text(answer.optString("proof"),18,INK).setTextIsSelectable(true);
                button("Проверить связь",false,this::works);
            });
        });
    }
    private void download(String route,String id){
        run("Сохраняем в галерею",()->api.save(route,id),msg->{note(msg);works();});
    }
    private void photo(JSONObject row){
        String id=row.optString("id");
        run("Открываем фото",()->api.preview("preview",body("id",id)),image->{
            screen("Ваша работа");picture(image);
            button("Сохранить превью",false,()->download("preview",id));
            boolean unlocked=row.optString("unlock_status").equals("unlocked");
            if(unlocked || account.optInt("originals")>0)
                button(unlocked?"Скачать оригинал":"Скачать без водяного знака · 1 оригинал",true,()->download("original",id));
            else text("Для скачивания оригинала выберите пакет в разделе баланса.",15,DIM);
            button("Все работы",false,this::works);
        });
    }

    private void dashboard(){
        screen("Мои работы · тест");
        text("Тестовые покупки без списания денег.",14,DIM);
        text("Обработок: "+account.optInt("edits")+"    ·    Оригиналов: "+account.optInt("originals"),16,INK);
        button("Обновить статус",false,this::works);
        JSONArray videos=account.optJSONArray("videos"),photos=account.optJSONArray("photos");
        boolean poll=false;
        if(videos.length()==0 && photos.length()==0)text("Здесь появятся готовые фотографии и видео.",15,DIM);
        for(int i=0;i<videos.length();i++){
            JSONObject row=videos.optJSONObject(i);
            String state=row.optString("state"),id=row.optString("id");
            String title="Видео";
            for(int j=0;j<KINDS.length;j++)if(KINDS[j].equals(row.optString("kind"))){title=NAMES[j];break;}
            text(title+" · "+row.optString("created_at").split("T")[0],16,INK);
            switch(state){
                case "awaiting_payment":
                    button("Тестовая оплата · 199 ₽",false,()->checkout(row));break;
                case "generated":case "delivered":
                    button("Скачать MP4",true,()->download("mp4",id));break;
                case "running":case "queued":
                    text("Оплачено · готовим видео",15,DIM);poll=true;break;
                case "refunded":text("Деньги возвращены",15,DIM);break;
                case "expired":text("Срок оплаты истёк",15,DIM);break;
                case "cancelled":text("Заказ отменён",15,DIM);break;
                default:
                    text("Тест не завершён. Средства не списаны.",15,DIM);
                    button("Связаться с поддержкой",false,()->link("https://ravuna.ru/contacts.html"));
            }
        }
        for(int i=0;i<photos.length();i++){
            JSONObject row=photos.optJSONObject(i);
            button("Фото №"+(photos.length()-i)+"   ·   "+row.optString("created_at").split("T")[0]+"    ›",false,()->photo(row));
        }
        text("Пакеты для фото",21,INK);
        JSONArray packs=account.optJSONArray("packages");
        for(int i=0;i<packs.length();i++){
            JSONObject p=packs.optJSONObject(i);
            String price=p.optInt("price")+" ₽";
            button("Обработок: "+p.optInt("edits")+"  ·  Оригиналов: "+p.optInt("originals")+"  ·  "+price,false,
                ()->requireDocs(()->run("Готовим оплату",()->api.call("package",body("code",p.getString("code"),"key",unique())),this::checkout)));
        }
        if(account.optBoolean("consent"))button("Отозвать согласие",false,()->new AlertDialog.Builder(this)
            .setMessage("Остановить новые отправки на обработку? Ваши прежние работы останутся доступны.")
            .setPositiveButton("Отозвать",(d,i)->run("Отзываем согласие",()->api.call("revoke",body()),r->works()))
            .setNegativeButton("Отмена",null).show());
        if(account.optBoolean("linked"))text("Связь с MAX подтверждена",15,DIM);
        else button("Связать с MAX · по желанию",false,this::pair);
        button("Выйти из аккаунта",false,()->run("Выходим",()->{
            try{api.call("logout",body());}finally{api.forget();}
            return true;
        },done->finish()));
        if(poll)timer.postDelayed(refresh,15000);
    }
}
