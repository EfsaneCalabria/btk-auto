BTK AKADEMI AUTOPILOT — ILK MASAUSTU SURUM

Bu paket Windows icin Python kaynak projesidir.

KURULUM
1. Python 3.10+ kurun.
2. Bu klasoru cikarin.
3. start.bat dosyasina cift tiklayin.
4. Ilk calistirmada kutuphaneler ve Chromium indirilir.
5. Tarayici acilinca BTK Akademi'ye kendiniz giris yapin ve kursun ders listesini acin.

ILK TEST
- Test modu varsayilan olarak aciktir: tik algilaninca siradaki dersi log'a yazar, tiklama yapmaz.
- Algilama dogruysa test modu onayini kaldirin.
- Otomatik gecis secenegi acik olmali.
- Yalnizca sayfada tamamlanma isareti algilandiginda siradaki ders satirina tiklama dener. Video hizlandirma/atlama veya sinav/katilim kontrolu asma yapmaz.

EXE OLUSTURMA
build_exe.bat dosyasini calistirin. PyInstaller ile dist klasorunde uygulama olusturmayi dener. Ilk surumde kaynak koduyla calistirmak daha kolaydir.

GIZLILIK
Giris bilgileri program tarafindan istenmez. Tarayici profili ve SQLite ilerleme kayitlari yerel bilgisayarda tutulur; harici sunucuya veri gonderilmez.

SINIRLAMA
BTK Akademi farkli kurslarda farkli HTML yapilari kullanabilir. Bu surum genel DOM sezgileriyle tik ve ders satirlarini bulmaya calisir; her kursta dogru calisma garantisi yoktur. Test modundaki loglari kontrol edin. Tik algilanmazsa ders listesi ekran goruntusu ve gerekirse sayfa HTML incelemesiyle secicileri uyarlayabiliriz.
